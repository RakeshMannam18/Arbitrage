"""
Place and supervise the two legs of a spot arbitrage (buy on one exchange, sell on the other).

Safety rules implemented here:
- Both legs are sent at the same time (two threads) to minimise price drift between them.
- Every order carries a unique clientOrderId, so an order whose placement timed out can be found again.
- If one leg is rejected, the other is cancelled immediately.
- Rejected / cancelled / expired orders are detected right away (no waiting for the timeout).
- On timeout, open legs are cancelled and the final fills are re-read.
- Any difference between bought and sold quantity is reported as `imbalance` with needs_attention=True.
- Order placement is never retried automatically (a retry could place a duplicate order).
"""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import ccxt

from arbitrage.marketutil import retry
from arbitrage.risk import RiskAssessment

TERMINAL_STATUSES = {"closed", "canceled", "cancelled", "expired", "rejected"}
_FILL_TOLERANCE = 1e-9  # relative


@dataclass(frozen=True)
class ExecutionOutcome:
    ok: bool
    reason: str

    buy_order_id: str | None
    sell_order_id: str | None

    buy_status: str | None
    sell_status: str | None

    buy_filled: float | None
    sell_filled: float | None

    imbalance: float = 0.0  # base bought minus base sold; non-zero means you hold an unhedged position
    needs_attention: bool = False
    buy_client_id: str | None = None
    sell_client_id: str | None = None
    events: tuple[str, ...] = field(default_factory=tuple)


@dataclass
class _Leg:
    side: str  # "buy" | "sell"
    exchange: str
    ex: ccxt.Exchange
    price: float
    client_id: str
    order_id: str | None = None
    status: str | None = None
    filled: float = 0.0
    error: str = ""
    unknown: bool = False  # placement outcome unknown (network error and not found afterwards)

    @property
    def placed(self) -> bool:
        return self.order_id is not None

    @property
    def done(self) -> bool:
        return self.status in TERMINAL_STATUSES


def _safe_float(v) -> float:
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _new_client_id(side: str) -> str:
    # <= 32 chars, letters/digits only: accepted by Binance, Bybit and Bitget
    return f"qa{side[0]}{uuid.uuid4().hex[:24]}"


class _Run:
    def __init__(self, plan: RiskAssessment, buy: _Leg, sell: _Leg) -> None:
        self.plan = plan
        self.buy = buy
        self.sell = sell
        self.events: list[str] = []

    def log(self, msg: str) -> None:
        self.events.append(f"{time.strftime('%H:%M:%S')} {msg}")

    # -------------------------------------------------- exchange calls
    def place(self, leg: _Leg) -> None:
        params = {"clientOrderId": leg.client_id}
        if self.plan.maker_only:
            params["postOnly"] = True
        try:
            o = leg.ex.create_order(self.plan.symbol, "limit", leg.side, self.plan.amount, leg.price, params)
            leg.order_id = str(o.get("id")) if o.get("id") is not None else None
            leg.status = o.get("status") or "open"
            leg.filled = _safe_float(o.get("filled"))
            self.log(f"{leg.side} placed on {leg.exchange}: id={leg.order_id}")
            if leg.order_id is None:
                leg.unknown = True
                leg.error = "exchange returned no order id"
        except ccxt.NetworkError as e:
            # The request may or may not have reached the exchange. Look for it by clientOrderId.
            leg.error = f"{type(e).__name__}: {e}"
            self.log(f"{leg.side} placement on {leg.exchange} uncertain ({type(e).__name__}); searching by client id")
            self.recover(leg)
        except Exception as e:  # rejected: insufficient funds, invalid order, post-only would match, ...
            leg.error = f"{type(e).__name__}: {e}"
            leg.status = "rejected"
            self.log(f"{leg.side} rejected on {leg.exchange}: {leg.error}")

    def recover(self, leg: _Leg) -> None:
        sym = self.plan.symbol
        for method in ("fetch_open_orders", "fetch_closed_orders", "fetch_canceled_orders"):
            if not leg.ex.has.get({"fetch_open_orders": "fetchOpenOrders",
                                   "fetch_closed_orders": "fetchClosedOrders",
                                   "fetch_canceled_orders": "fetchCanceledOrders"}[method]):
                continue
            try:
                orders = retry(getattr(leg.ex, method), sym)
            except Exception:
                continue
            for o in orders or []:
                if o.get("clientOrderId") == leg.client_id:
                    leg.order_id = str(o.get("id"))
                    leg.status = o.get("status")
                    leg.filled = _safe_float(o.get("filled"))
                    leg.unknown = False
                    leg.error = ""
                    self.log(f"{leg.side} found on {leg.exchange} via client id: id={leg.order_id}")
                    return
        leg.unknown = True
        self.log(f"{leg.side} on {leg.exchange}: order NOT found; it was probably not placed, verify manually")

    def refresh(self, leg: _Leg) -> None:
        if not leg.placed:
            return
        params = {"acknowledged": True} if leg.ex.id == "bybit" else {}
        try:
            o = retry(leg.ex.fetch_order, leg.order_id, self.plan.symbol, params)
            leg.status = o.get("status") or leg.status
            leg.filled = max(leg.filled, _safe_float(o.get("filled")))
        except Exception as e:
            self.log(f"status check failed on {leg.exchange}: {type(e).__name__}")

    def cancel(self, leg: _Leg) -> None:
        if not leg.placed or leg.done:
            return
        try:
            retry(leg.ex.cancel_order, leg.order_id, self.plan.symbol)
            self.log(f"{leg.side} cancelled on {leg.exchange}")
        except ccxt.OrderNotFound:
            self.log(f"{leg.side} on {leg.exchange} already closed when cancelling")
        except Exception as e:
            self.log(f"cancel failed on {leg.exchange}: {type(e).__name__}: {e}")
        self.refresh(leg)

    # -------------------------------------------------- result
    def fully_filled(self, leg: _Leg) -> bool:
        return leg.filled >= self.plan.amount * (1 - _FILL_TOLERANCE)

    def outcome(self, reason: str) -> ExecutionOutcome:
        imbalance = self.buy.filled - self.sell.filled
        unhedged = abs(imbalance) > self.plan.amount * 1e-6
        ok = self.fully_filled(self.buy) and self.fully_filled(self.sell)
        needs_attention = unhedged or self.buy.unknown or self.sell.unknown
        if unhedged:
            base = self.plan.symbol.split("/")[0]
            where = self.plan.buy_exchange if imbalance > 0 else self.plan.sell_exchange
            reason += (
                f" | UNHEDGED: {'bought' if imbalance > 0 else 'sold'} {abs(imbalance):g} {base} more than the other leg "
                f"(on {where}). Check your balances and close the position manually if needed."
            )
        if self.buy.unknown or self.sell.unknown:
            reason += " | An order's status is unknown: check open orders on the exchange."
        return ExecutionOutcome(
            ok=ok,
            reason=reason,
            buy_order_id=self.buy.order_id,
            sell_order_id=self.sell.order_id,
            buy_status=self.buy.status,
            sell_status=self.sell.status,
            buy_filled=self.buy.filled,
            sell_filled=self.sell.filled,
            imbalance=imbalance,
            needs_attention=needs_attention,
            buy_client_id=self.buy.client_id,
            sell_client_id=self.sell.client_id,
            events=tuple(self.events),
        )


def execute_spot_arbitrage(
    *,
    ex_buy: ccxt.Exchange,
    ex_sell: ccxt.Exchange,
    plan: RiskAssessment,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.5,
) -> ExecutionOutcome:
    """Place a limit buy on ex_buy and a limit sell on ex_sell for plan.amount, then supervise both."""
    if not plan.ok or plan.amount <= 0:
        raise ValueError(f"Refusing to execute a plan that did not pass risk checks: {plan.reason or 'amount is 0'}")

    run = _Run(
        plan,
        _Leg("buy", plan.buy_exchange, ex_buy, plan.buy_price, _new_client_id("buy")),
        _Leg("sell", plan.sell_exchange, ex_sell, plan.sell_price, _new_client_id("sell")),
    )

    # 1. Send both legs at the same time.
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run.place, (run.buy, run.sell)))

    buy, sell = run.buy, run.sell

    # 2. One or both legs failed to place.
    if not buy.placed and not sell.placed:
        return run.outcome(f"Both orders failed: buy: {buy.error or 'unknown'} | sell: {sell.error or 'unknown'}")
    if not buy.placed or not sell.placed:
        failed, other = (buy, sell) if not buy.placed else (sell, buy)
        run.cancel(other)
        return run.outcome(f"{failed.side.capitalize()} order failed ({failed.error}); {other.side} order cancelled")

    # 3. Supervise until both are done, one is dead, or timeout.
    deadline = time.time() + max(0.0, timeout_seconds)
    while True:
        for leg in (buy, sell):
            if not leg.done:
                run.refresh(leg)
        if buy.done and sell.done:
            break
        dead = [leg for leg in (buy, sell) if leg.done and not run.fully_filled(leg)]
        if dead:
            run.log(f"{dead[0].side} ended as '{dead[0].status}' without filling; cancelling the other leg")
            for leg in (buy, sell):
                run.cancel(leg)
            break
        if time.time() >= deadline:
            run.log("timeout reached; cancelling open legs")
            for leg in (buy, sell):
                run.cancel(leg)
            break
        time.sleep(max(0.05, poll_interval_seconds))

    for leg in (buy, sell):  # final, authoritative fill numbers
        run.refresh(leg)

    if run.fully_filled(buy) and run.fully_filled(sell):
        return run.outcome("Both legs filled")
    return run.outcome(
        f"Not fully filled (buy {buy.status} {buy.filled:g}/{plan.amount:g}, sell {sell.status} {sell.filled:g}/{plan.amount:g})"
    )

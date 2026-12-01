from __future__ import annotations

from dataclasses import dataclass, field, replace

import ccxt

from arbitrage.marketutil import (
    check_limits,
    depth_at_or_better,
    market_or_none,
    retry,
    round_amount,
    round_price,
    taker_fee_bps,
)


class RiskError(Exception):
    pass


@dataclass(frozen=True)
class RiskConfig:
    """
    Conservative controls for dual-leg spot execution.

    - min_net_bps:      skip trades whose estimated edge after fees is below this
    - max_net_bps:      skip "too good to be true" edges (usually different tokens sharing a ticker,
                        or deposits/withdrawals halted). 0 disables the check.
    - max_notional:     maximum trade value in quote currency (always enforced, also with a fixed amount)
    - price_offset_bps: buy += offset, sell -= offset to improve fill chance
    - maker_only:       post-only orders (uses maker fees in the estimate)
    - balance_buffer:   fraction of free balance kept unused, for fees and rounding
    """

    min_net_bps: float = 5.0
    max_notional: float = 100.0
    price_offset_bps: float = 0.0
    maker_only: bool = False
    max_net_bps: float = 300.0
    balance_buffer: float = 0.005


@dataclass(frozen=True)
class RiskAssessment:
    ok: bool
    reason: str

    symbol: str
    buy_exchange: str
    sell_exchange: str

    buy_price: float
    sell_price: float
    gross_bps: float
    est_net_bps: float

    amount: float
    notional: float  # amount * buy_price

    maker_only: bool

    buy_fee_bps: float = 0.0
    sell_fee_bps: float = 0.0
    depth_amount: float = 0.0  # quantity available at our prices on both books
    balances_checked: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _symbol_base_quote(symbol: str) -> tuple[str, str]:
    if "/" in symbol:
        base, quote = symbol.split("/", 1)
        return base, quote.split(":")[0]
    return symbol, ""


def _bps(a: float, b: float) -> float:
    if a <= 0 or b <= 0:
        return float("nan")
    return (b - a) / a * 10_000.0


def _get_free(balance: dict, currency: str) -> float:
    currency = currency.upper()
    if isinstance(balance.get("free"), dict):
        return float(balance["free"].get(currency) or 0.0)
    v = balance.get(currency)
    if isinstance(v, dict) and "free" in v:
        return float(v.get("free") or 0.0)
    return 0.0


def assess_spot_arbitrage(
    *,
    ex_buy: ccxt.Exchange,
    ex_sell: ccxt.Exchange,
    symbol: str,
    buy_exchange: str,
    sell_exchange: str,
    config: RiskConfig,
    amount_override: float | None = None,
) -> RiskAssessment:
    """
    Re-check a spread against live order books and balances, and size a trade both exchanges accept.

    Never raises for business reasons: returns ok=False with a readable `reason`.
    Network/auth errors from the exchange still raise (callers show them).
    """
    plan = RiskAssessment(
        ok=False,
        reason="",
        symbol=symbol,
        buy_exchange=buy_exchange,
        sell_exchange=sell_exchange,
        buy_price=0.0,
        sell_price=0.0,
        gross_bps=float("nan"),
        est_net_bps=float("nan"),
        amount=0.0,
        notional=0.0,
        maker_only=config.maker_only,
    )

    def reject(reason: str, **changes) -> RiskAssessment:
        return replace(plan, ok=False, reason=reason, amount=0.0, notional=0.0, **changes)

    if buy_exchange == sell_exchange:
        return reject("Buy and sell exchange must differ")

    base, quote = _symbol_base_quote(symbol)
    if not base or not quote:
        return reject(f"Unexpected symbol format: {symbol}")

    if amount_override is not None and float(amount_override) <= 0:
        return reject("Fixed amount must be greater than 0")

    for ex, name in ((ex_buy, buy_exchange), (ex_sell, sell_exchange)):
        if market_or_none(ex, symbol) is None:
            return reject(f"{symbol} is not an active spot market on {name}")

    ob_buy = retry(ex_buy.fetch_order_book, symbol, limit=20)
    ob_sell = retry(ex_sell.fetch_order_book, symbol, limit=20)
    if not ob_buy.get("asks") or not ob_sell.get("bids"):
        return reject("Order book is empty on one side")

    best_ask = float(ob_buy["asks"][0][0])
    best_bid = float(ob_sell["bids"][0][0])
    if best_ask <= 0 or best_bid <= 0:
        return reject("Invalid order book prices")

    buy_price = round_price(ex_buy, symbol, best_ask * (1.0 + config.price_offset_bps / 10_000.0))
    sell_price = round_price(ex_sell, symbol, best_bid * (1.0 - config.price_offset_bps / 10_000.0))
    gross_bps = _bps(buy_price, sell_price)

    fee_buy = taker_fee_bps(ex_buy, symbol, maker=config.maker_only)
    fee_sell = taker_fee_bps(ex_sell, symbol, maker=config.maker_only)
    est_net_bps = gross_bps - fee_buy - fee_sell
    plan = replace(
        plan,
        buy_price=buy_price,
        sell_price=sell_price,
        gross_bps=gross_bps,
        est_net_bps=est_net_bps,
        buy_fee_bps=fee_buy,
        sell_fee_bps=fee_sell,
    )

    if not (est_net_bps > 0):
        return reject(f"Net edge not positive (est_net_bps={est_net_bps:.2f})")
    if est_net_bps < config.min_net_bps:
        return reject(f"Below min_net_bps (est_net_bps={est_net_bps:.2f}, min={config.min_net_bps:.2f})")
    if config.max_net_bps and est_net_bps > config.max_net_bps:
        return reject(
            f"Edge {est_net_bps:.0f} bps is above the {config.max_net_bps:.0f} bps safety limit. "
            "This usually means the two exchanges list different tokens under the same ticker, "
            "or deposits/withdrawals are suspended. Verify manually before raising the limit."
        )

    # Liquidity actually available at our limit prices (both books).
    depth = min(
        depth_at_or_better(ob_buy["asks"], buy_price, "buy"),
        depth_at_or_better(ob_sell["bids"], sell_price, "sell"),
    )
    plan = replace(plan, depth_amount=depth)
    if depth <= 0:
        return reject("No liquidity at the planned prices")

    warnings: list[str] = []
    candidates: dict[str, float] = {
        "max trade size": config.max_notional / buy_price,
        "order book depth": depth,
    }
    if amount_override is not None:
        candidates["fixed amount"] = float(amount_override)

    # Balances: buy side needs quote (+fee), sell side needs base.
    balances_checked = False
    try:
        buy_balance = retry(ex_buy.fetch_balance)
        sell_balance = retry(ex_sell.fetch_balance)
        balances_checked = True
    except ccxt.AuthenticationError as e:
        if amount_override is None:
            return reject(f"Cannot read balances (API keys missing or invalid): {e}")
        warnings.append("Balances not verified (no valid API keys); orders may be rejected.")
    except ccxt.ArgumentsRequired as e:  # ccxt raises this when apiKey/secret are not set
        if amount_override is None:
            return reject(f"Cannot read balances (API keys missing): {e}")
        warnings.append("Balances not verified (no API keys); orders may be rejected.")

    if balances_checked:
        quote_free = _get_free(buy_balance, quote)
        base_free = _get_free(sell_balance, base)
        if quote_free <= 0:
            return reject(f"No free {quote} on {buy_exchange} to buy with")
        if base_free <= 0:
            return reject(f"No free {base} on {sell_exchange} to sell")
        keep = 1.0 - config.balance_buffer
        candidates[f"{quote} balance on {buy_exchange}"] = quote_free * keep / (buy_price * (1 + fee_buy / 10_000.0))
        candidates[f"{base} balance on {sell_exchange}"] = base_free * keep

    limiting = min(candidates, key=candidates.get)
    raw_amount = candidates[limiting]
    if amount_override is not None and raw_amount < float(amount_override):
        warnings.append(f"Fixed amount reduced from {float(amount_override):g} to {raw_amount:.8g} (limited by {limiting}).")

    amount = round_amount(ex_buy, ex_sell, symbol, raw_amount)
    if amount <= 0:
        return reject(f"Amount rounds to 0 at the exchanges' step size (limited by {limiting})")

    for ex, name, price in ((ex_buy, buy_exchange, buy_price), (ex_sell, sell_exchange, sell_price)):
        problem = check_limits(ex, name, symbol, amount, price)
        if problem:
            return reject(f"{problem} (limited by {limiting})")

    return replace(
        plan,
        ok=True,
        reason="",
        amount=amount,
        notional=amount * buy_price,
        balances_checked=balances_checked,
        warnings=tuple(warnings),
    )

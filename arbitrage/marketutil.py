"""
Small, well-tested helpers shared by the scanner, risk checks and execution.

- retry():          retry *read-only* calls on transient network errors (never use it for create_order)
- taker_fee_bps():  per-market fee in basis points
- round_amount():   amount rounded so BOTH exchanges accept the exact same quantity
- round_price():    price rounded to the exchange's tick size
- check_limits():   exchange minimum/maximum order size and value
"""

from __future__ import annotations

import time
from typing import Any, Callable, TypeVar

import ccxt

T = TypeVar("T")

# Errors where repeating the same read is safe and likely to succeed.
TRANSIENT_ERRORS = (ccxt.NetworkError,)  # includes RequestTimeout, DDoSProtection, ExchangeNotAvailable

DEFAULT_TAKER_BPS = 10.0  # 0.10% when an exchange does not publish a fee


def retry(fn: Callable[..., T], *args: Any, attempts: int = 3, base_delay: float = 0.4, **kwargs: Any) -> T:
    """Call fn, retrying transient network errors with exponential backoff."""
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except TRANSIENT_ERRORS:
            if i == attempts - 1:
                raise
            time.sleep(base_delay * (2**i))
    raise RuntimeError("unreachable")


def ensure_markets(ex: ccxt.Exchange) -> None:
    if not getattr(ex, "markets", None):
        retry(ex.load_markets)


def market_or_none(ex: ccxt.Exchange, symbol: str) -> dict | None:
    ensure_markets(ex)
    m = (ex.markets or {}).get(symbol)
    if not m or not m.get("spot", True):
        return None
    if m.get("active") is False:  # None means "unknown", treat as active
        return None
    return m


def taker_fee_bps(ex: ccxt.Exchange, symbol: str | None = None, maker: bool = False) -> float:
    """Fee in bps for a market (maker or taker), falling back to exchange-wide, then 10 bps."""
    key = "maker" if maker else "taker"
    if symbol:
        m = (getattr(ex, "markets", None) or {}).get(symbol) or {}
        if m.get(key) is not None:
            return float(m[key]) * 10_000.0
    trading = (getattr(ex, "fees", None) or {}).get("trading") or {}
    if trading.get(key) is not None:
        return float(trading[key]) * 10_000.0
    return DEFAULT_TAKER_BPS


def _to_precision(fn: Callable[[str, float], str], symbol: str, value: float) -> float:
    try:
        return float(fn(symbol, value))
    except (ccxt.InvalidOrder, ccxt.ArgumentsRequired, ValueError, TypeError):
        # ccxt raises when the rounded value would be 0
        return 0.0


def round_amount(ex_a: ccxt.Exchange, ex_b: ccxt.Exchange, symbol: str, amount: float) -> float:
    """
    Largest amount <= `amount` that both exchanges accept unchanged.

    Exchanges often have different step sizes (e.g. 0.001 vs 0.01). Sending a quantity
    that one side silently rounds down would leave the two legs mismatched.
    """
    a = amount
    for _ in range(4):
        a1 = _to_precision(ex_a.amount_to_precision, symbol, a)
        a2 = _to_precision(ex_b.amount_to_precision, symbol, a1)
        if a2 <= 0:
            return 0.0
        if a2 == a1 and _to_precision(ex_a.amount_to_precision, symbol, a2) == a2:
            return a2
        a = min(a1, a2)
    return 0.0


def round_price(ex: ccxt.Exchange, symbol: str, price: float) -> float:
    p = _to_precision(ex.price_to_precision, symbol, price)
    return p if p > 0 else price


def check_limits(ex: ccxt.Exchange, ex_name: str, symbol: str, amount: float, price: float) -> str:
    """Return a human-readable reason if the order breaks exchange limits, else ''."""
    m = (getattr(ex, "markets", None) or {}).get(symbol) or {}
    limits = m.get("limits") or {}
    amt = limits.get("amount") or {}
    cost = limits.get("cost") or {}
    notional = amount * price
    if amt.get("min") and amount < float(amt["min"]):
        return f"{ex_name}: amount {amount:g} is below the minimum {float(amt['min']):g}"
    if amt.get("max") and amount > float(amt["max"]):
        return f"{ex_name}: amount {amount:g} is above the maximum {float(amt['max']):g}"
    if cost.get("min") and notional < float(cost["min"]):
        return f"{ex_name}: order value {notional:.4f} is below the minimum {float(cost['min']):g}"
    return ""


def depth_at_or_better(levels: list, limit_price: float, side: str) -> float:
    """
    Total quantity available at `limit_price` or better.
    side='buy'  -> sum asks priced <= limit_price
    side='sell' -> sum bids priced >= limit_price
    """
    total = 0.0
    for level in levels or []:
        price, qty = float(level[0]), float(level[1])
        if (side == "buy" and price <= limit_price) or (side == "sell" and price >= limit_price):
            total += qty
        else:
            break
    return total

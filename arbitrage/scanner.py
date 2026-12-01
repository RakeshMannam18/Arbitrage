from __future__ import annotations

from dataclasses import dataclass

import ccxt

from arbitrage.marketutil import ensure_markets, retry, taker_fee_bps


@dataclass(frozen=True)
class SpreadQuote:
    """Executable cross-venue spread for one direction (buy A, sell B)."""

    symbol: str
    buy_exchange: str
    sell_exchange: str
    buy_price: float
    sell_price: float
    gross_bps: float
    est_net_bps: float
    buy_size: float = 0.0  # base quantity at the best ask on the buy exchange
    sell_size: float = 0.0  # base quantity at the best bid on the sell exchange

    @property
    def top_liquidity_quote(self) -> float:
        """Value (in quote currency) tradable at the top-of-book prices on both sides."""
        return min(self.buy_size, self.sell_size) * self.buy_price


def _bps(a: float, b: float) -> float:
    if not a or not b or a <= 0 or b <= 0:
        return float("nan")
    return (b - a) / a * 10_000.0


def _active_spot(ex: ccxt.Exchange) -> set[str]:
    ensure_markets(ex)
    return {
        s
        for s, m in ex.markets.items()
        if m.get("spot") and m.get("active") is not False  # None = unknown, keep
    }


def common_spot_symbols(ex_a: ccxt.Exchange, ex_b: ccxt.Exchange) -> set[str]:
    return _active_spot(ex_a) & _active_spot(ex_b)


def estimate_taker_fee_bps(exchange: ccxt.Exchange) -> float:
    """Exchange-wide taker fee in bps (kept for backwards compatibility)."""
    ensure_markets(exchange)
    return taker_fee_bps(exchange)


def _symbol_base_quote(symbol: str) -> tuple[str, str]:
    if "/" in symbol:
        base, quote = symbol.split("/", 1)
        return base, quote
    return symbol, ""


def _filter_symbols(
    common: list[str],
    symbols: list[str] | None,
    coins: list[str] | None,
    quote: str | None,
    quotes: list[str] | None,
) -> list[str]:
    if symbols:
        wanted = {s.strip().upper() for s in symbols}
        return [s for s in common if s.upper() in wanted]
    coins_set = {c.upper() for c in coins} if coins else None
    quotes_set = {q.upper() for q in quotes} if quotes else ({quote.upper()} if quote else None)
    out = []
    for s in common:
        base, q = _symbol_base_quote(s)
        if coins_set and base.upper() not in coins_set:
            continue
        if quotes_set and q.upper() not in quotes_set:
            continue
        out.append(s)
    return out


def _book_tops(ex: ccxt.Exchange, symbols: list[str]) -> dict[str, tuple[float, float, float, float]]:
    """
    Best bid/ask for many symbols in ONE request: {symbol: (bid, bid_size, ask, ask_size)}.
    Returns {} if the exchange can't do it (callers fall back to per-symbol order books).
    """
    try:
        data = retry(ex.fetch_bids_asks) if ex.has.get("fetchBidsAsks") else retry(ex.fetch_tickers)
    except Exception:
        return {}
    wanted = set(symbols)
    out = {}
    for sym, t in (data or {}).items():
        if sym not in wanted:
            continue
        bid, ask = t.get("bid"), t.get("ask")
        if bid and ask and bid > 0 and ask > 0:
            out[sym] = (float(bid), float(t.get("bidVolume") or 0), float(ask), float(t.get("askVolume") or 0))
    return out


def _best_direction(
    sym: str,
    a_name: str,
    b_name: str,
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    fee_a: float,
    fee_b: float,
) -> SpreadQuote | None:
    bid_a, bid_a_sz, ask_a, ask_a_sz = a
    bid_b, bid_b_sz, ask_b, ask_b_sz = b
    g1 = _bps(ask_a, bid_b)  # buy A, sell B
    g2 = _bps(ask_b, bid_a)  # buy B, sell A
    n1, n2 = g1 - fee_a - fee_b, g2 - fee_a - fee_b
    if n1 == n1 and n1 > 0 and (n2 != n2 or n1 >= n2):  # x == x is False for NaN
        return SpreadQuote(sym, a_name, b_name, ask_a, bid_b, g1, n1, ask_a_sz, bid_b_sz)
    if n2 == n2 and n2 > 0:
        return SpreadQuote(sym, b_name, a_name, ask_b, bid_a, g2, n2, ask_b_sz, bid_a_sz)
    return None


def _order_book_top(ex: ccxt.Exchange, sym: str) -> tuple[float, float, float, float] | None:
    try:
        ob = retry(ex.fetch_order_book, sym, limit=5)
    except Exception:
        return None
    if not ob.get("asks") or not ob.get("bids"):
        return None
    return (float(ob["bids"][0][0]), float(ob["bids"][0][1]), float(ob["asks"][0][0]), float(ob["asks"][0][1]))


def scan_cross_spread(
    ex_a: ccxt.Exchange,
    ex_b: ccxt.Exchange,
    ex_a_name: str,
    ex_b_name: str,
    symbols: list[str] | None = None,
    coins: list[str] | None = None,
    quote: str | None = None,
    quotes: list[str] | None = None,
    top_n: int = 20,
) -> list[SpreadQuote]:
    """
    Compare best ask on one venue vs best bid on the other.

    1. One bulk request per exchange for best bid/ask of every symbol (fast pre-filter).
    2. Candidates are re-checked against each exchange's live order book before being returned.
    Falls back to per-symbol order books when bulk prices are unavailable.

    Positive est_net_bps suggests theoretical edge after taker fees on both legs.
    Slippage, withdrawal and transfer latency are not modelled.
    """
    common = _filter_symbols(sorted(common_spot_symbols(ex_a, ex_b)), symbols, coins, quote, quotes)
    if not common:
        return []

    tops_a = _book_tops(ex_a, common)
    tops_b = _book_tops(ex_b, common)

    if tops_a and tops_b:
        prelim = []
        for sym in common:
            if sym in tops_a and sym in tops_b:
                q = _best_direction(
                    sym, ex_a_name, ex_b_name, tops_a[sym], tops_b[sym],
                    taker_fee_bps(ex_a, sym), taker_fee_bps(ex_b, sym),
                )
                if q:
                    prelim.append(q)
        prelim.sort(key=lambda q: q.est_net_bps, reverse=True)
        to_confirm = [q.symbol for q in prelim[: max(top_n * 2, 10)]]
        # Symbols the bulk call did not cover: check individually if there are only a few.
        missing = [s for s in common if s not in tops_a or s not in tops_b]
        if len(missing) <= 30:
            to_confirm += missing
    else:
        to_confirm = common

    results: list[SpreadQuote] = []
    for sym in to_confirm:
        a = _order_book_top(ex_a, sym)
        b = _order_book_top(ex_b, sym)
        if not a or not b:
            continue
        q = _best_direction(sym, ex_a_name, ex_b_name, a, b, taker_fee_bps(ex_a, sym), taker_fee_bps(ex_b, sym))
        if q:
            results.append(q)

    results.sort(key=lambda q: q.est_net_bps, reverse=True)
    return results[:top_n]

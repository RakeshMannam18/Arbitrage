"""
In-memory stand-in for a ccxt exchange, so risk checks and order execution can be tested
against failure scenarios without network access or real money.
"""

from __future__ import annotations

import math
from typing import Any

import ccxt


class FakeExchange:
    def __init__(
        self,
        id: str = "fake",
        *,
        books: dict[str, tuple[list, list]] | None = None,  # symbol -> (bids, asks)
        balance: dict | Exception | None = None,
        step: float = 0.001,
        tick: float = 0.01,
        min_amount: float = 0.0,
        min_cost: float = 0.0,
        taker: float = 0.001,
        active: bool | None = True,
        fill_mode: str = "fill",  # fill | partial:<fraction> | none | reject
        create_error: Exception | None = None,
        create_error_but_placed: bool = False,
        bulk_prices: bool = True,
    ) -> None:
        self.id = id
        self.books = books if books is not None else {"BTC/USDT": ([[100.0, 10.0]], [[100.1, 10.0]])}
        self.balance = balance if balance is not None else {"free": {"USDT": 1_000_000.0, "BTC": 1_000.0}}
        self.step, self.tick = step, tick
        self.fees = {"trading": {"taker": taker, "maker": taker}}
        self.markets = {
            sym: {
                "symbol": sym,
                "spot": True,
                "active": active,
                "taker": taker,
                "maker": taker,
                "limits": {"amount": {"min": min_amount or None}, "cost": {"min": min_cost or None}},
            }
            for sym in self.books
        }
        self.fill_mode = fill_mode
        self.create_error = create_error
        self.create_error_but_placed = create_error_but_placed
        self.has = {
            "fetchOpenOrders": True,
            "fetchClosedOrders": True,
            "fetchCanceledOrders": False,
            "fetchBidsAsks": bulk_prices,
        }
        self.bulk_prices = bulk_prices
        self.orders: dict[str, dict] = {}
        self.created: list[dict] = []
        self.cancelled: list[str] = []
        self.calls: dict[str, int] = {}

    # -------------------------------------------------- helpers
    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    # -------------------------------------------------- market data
    def load_markets(self, reload: bool = False):
        self._count("load_markets")
        return self.markets

    def fetch_order_book(self, symbol: str, limit: int | None = None):
        self._count("fetch_order_book")
        bids, asks = self.books[symbol]
        return {"bids": bids, "asks": asks}

    def fetch_bids_asks(self, symbols=None):
        self._count("fetch_bids_asks")
        if not self.bulk_prices:
            raise ccxt.NotSupported("no bulk prices")
        out = {}
        for sym, (bids, asks) in self.books.items():
            if bids and asks:
                out[sym] = {"bid": bids[0][0], "bidVolume": bids[0][1], "ask": asks[0][0], "askVolume": asks[0][1]}
        return out

    def fetch_tickers(self, symbols=None):
        return self.fetch_bids_asks(symbols)

    def fetch_balance(self):
        self._count("fetch_balance")
        if isinstance(self.balance, Exception):
            raise self.balance
        return self.balance

    # -------------------------------------------------- precision
    def amount_to_precision(self, symbol: str, amount: float) -> str:
        v = math.floor(amount / self.step + 1e-9) * self.step
        if v <= 0:
            raise ccxt.InvalidOrder("amount must be greater than minimum amount precision")
        return f"{v:.10f}".rstrip("0").rstrip(".")

    def price_to_precision(self, symbol: str, price: float) -> str:
        v = round(price / self.tick) * self.tick
        return f"{v:.10f}".rstrip("0").rstrip(".")

    # -------------------------------------------------- trading
    def create_order(self, symbol, type, side, amount, price, params=None):
        self._count("create_order")
        params = params or {}
        self.created.append({"symbol": symbol, "type": type, "side": side, "amount": amount, "price": price, "params": params})
        if self.create_error is not None and not self.create_error_but_placed:
            raise self.create_error
        oid = f"{self.id}-{len(self.orders) + 1}"
        self.orders[oid] = {
            "id": oid,
            "clientOrderId": params.get("clientOrderId"),
            "status": "open",
            "filled": 0.0,
            "amount": amount,
            "symbol": symbol,
            "_progressed": False,
        }
        if self.create_error is not None:  # e.g. timeout after the exchange accepted the order
            raise self.create_error
        return {k: v for k, v in self.orders[oid].items() if not k.startswith("_")}

    def _progress(self, o: dict) -> None:
        if o["_progressed"] or o["status"] != "open":
            return
        o["_progressed"] = True
        mode = self.fill_mode
        if mode == "fill":
            o["filled"], o["status"] = o["amount"], "closed"
        elif mode.startswith("partial:"):
            o["filled"] = o["amount"] * float(mode.split(":")[1])
        elif mode == "reject":
            o["status"] = "rejected"

    def fetch_order(self, id, symbol=None, params=None):
        self._count("fetch_order")
        params = params or {}
        if self.id == "bybit" and not params.get("acknowledged"):
            raise ccxt.ArgumentsRequired("bybit fetchOrder() can only access an order if it is in last 500 orders")
        o = self.orders.get(id)
        if o is None:
            raise ccxt.OrderNotFound(id)
        self._progress(o)
        return {k: v for k, v in o.items() if not k.startswith("_")}

    def cancel_order(self, id, symbol=None, params=None):
        self._count("cancel_order")
        o = self.orders.get(id)
        if o is not None:
            self._progress(o)  # fills happen on the exchange whether or not anyone polled
        if o is None or o["status"] != "open":
            raise ccxt.OrderNotFound(id)
        o["status"] = "canceled"
        self.cancelled.append(id)
        return {"id": id, "status": "canceled"}

    def _list(self, statuses: set[str], symbol: str | None) -> list[dict]:
        return [
            {k: v for k, v in o.items() if not k.startswith("_")}
            for o in self.orders.values()
            if o["status"] in statuses and (symbol is None or o["symbol"] == symbol)
        ]

    def fetch_open_orders(self, symbol=None, *a: Any, **k: Any):
        self._count("fetch_open_orders")
        return self._list({"open"}, symbol)

    def fetch_closed_orders(self, symbol=None, *a: Any, **k: Any):
        self._count("fetch_closed_orders")
        return self._list({"closed"}, symbol)


def book(bid: float, ask: float, size: float = 10.0) -> tuple[list, list]:
    return ([[bid, size]], [[ask, size]])

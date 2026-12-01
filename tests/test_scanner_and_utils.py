import json

import pytest

from arbitrage.app_config import load_json_config, save_json_config
from arbitrage.applog import _redact_url, redact
from arbitrage.marketutil import depth_at_or_better, round_amount
from arbitrage.scanner import scan_cross_spread
from tests.fakes import FakeExchange, book


def _exchanges(**kw):
    books_a = {"BTC/USDT": book(99.9, 100.0), "ETH/USDT": book(10.0, 10.01), "ETH/EUR": book(9.0, 9.01)}
    books_b = {"BTC/USDT": book(101.0, 101.1), "ETH/USDT": book(10.0, 10.01), "ETH/EUR": book(9.5, 9.51)}
    return FakeExchange("a", books=books_a, **kw), FakeExchange("b", books=books_b, **kw)


def test_scan_finds_spread_and_confirms_with_order_book():
    a, b = _exchanges()
    rows = scan_cross_spread(a, b, "a", "b", quote="USDT")
    assert [r.symbol for r in rows] == ["BTC/USDT"]
    r = rows[0]
    assert (r.buy_exchange, r.sell_exchange) == ("a", "b")
    assert r.top_liquidity_quote == pytest.approx(10 * 100.0)
    # one bulk price call per exchange; order books only for the candidate, not every symbol
    assert a.calls["fetch_bids_asks"] == 1
    assert a.calls["fetch_order_book"] == 1


def test_quote_filter_works_without_coins():
    a, b = _exchanges()
    rows = scan_cross_spread(a, b, "a", "b", quote="USDT")
    assert all(r.symbol.endswith("/USDT") for r in rows)
    rows_all = scan_cross_spread(a, b, "a", "b")
    assert "ETH/EUR" in {r.symbol for r in rows_all}


def test_scan_falls_back_to_order_books_when_bulk_prices_fail():
    a, b = _exchanges(bulk_prices=False)
    rows = scan_cross_spread(a, b, "a", "b", quote="USDT")
    assert [r.symbol for r in rows] == ["BTC/USDT"]


def test_inactive_markets_are_skipped():
    a, b = _exchanges(active=False)
    assert scan_cross_spread(a, b, "a", "b") == []


def test_round_amount_uses_coarser_step():
    a, b = FakeExchange("a", step=0.001), FakeExchange("b", step=0.1)
    assert round_amount(a, b, "BTC/USDT", 1.23456) == pytest.approx(1.2)
    assert round_amount(a, b, "BTC/USDT", 0.05) == 0.0


def test_depth_at_or_better():
    asks = [[100, 1], [100.5, 2], [101, 5]]
    assert depth_at_or_better(asks, 100.5, "buy") == 3
    bids = [[101, 1], [100.8, 2], [100, 5]]
    assert depth_at_or_better(bids, 100.8, "sell") == 3


def test_secrets_are_masked():
    url = "https://api.binance.com/api/v3/account?timestamp=1&signature=abc123"
    assert "abc123" not in _redact_url(url)
    assert "signature=***" in _redact_url(url)
    assert "abc123" not in redact(f"binance GET {url} 401")


def test_invalid_config_gives_readable_error(tmp_path):
    p = tmp_path / "config.json"
    p.write_text('{"scan": {"top": 20,}}', encoding="utf-8")
    with pytest.raises(ValueError, match="line 1"):
        load_json_config(str(p))


def test_atomic_save_roundtrip(tmp_path):
    p = tmp_path / "config.json"
    save_json_config({"a": 1}, p)
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 1}
    assert not [f for f in tmp_path.iterdir() if f.suffix == ".tmp"]

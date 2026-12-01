import time

import ccxt
import pytest

from arbitrage.execution import execute_spot_arbitrage
from arbitrage.risk import RiskAssessment
from tests.fakes import FakeExchange

SYM = "BTC/USDT"


def _plan(amount=1.0, ok=True, buy="buyx", sell="sellx"):
    return RiskAssessment(
        ok=ok, reason="" if ok else "nope", symbol=SYM, buy_exchange=buy, sell_exchange=sell,
        buy_price=100.0, sell_price=101.0, gross_bps=100.0, est_net_bps=80.0,
        amount=amount, notional=amount * 100.0, maker_only=False,
    )


def _run(ex_buy, ex_sell, plan=None, timeout=1.0):
    return execute_spot_arbitrage(
        ex_buy=ex_buy, ex_sell=ex_sell, plan=plan or _plan(ex_buy.id and 1.0, buy=ex_buy.id, sell=ex_sell.id),
        timeout_seconds=timeout, poll_interval_seconds=0.01,
    )


def test_both_legs_fill():
    buy, sell = FakeExchange("buyx"), FakeExchange("sellx")
    out = _run(buy, sell)
    assert out.ok and not out.needs_attention
    assert out.imbalance == 0
    # every order carries a unique client id so it can be recovered after a timeout
    ids = {buy.created[0]["params"]["clientOrderId"], sell.created[0]["params"]["clientOrderId"]}
    assert len(ids) == 2 and all(ids)


def test_sell_rejected_cancels_the_buy():
    buy = FakeExchange("buyx", fill_mode="none")
    sell = FakeExchange("sellx", create_error=ccxt.InsufficientFunds("not enough BTC"))
    out = _run(buy, sell)
    assert not out.ok
    assert buy.cancelled, "the buy leg must be cancelled when the sell leg fails"
    assert out.imbalance == 0 and not out.needs_attention
    assert "Sell order failed" in out.reason


def test_sell_rejected_after_buy_partially_filled_flags_unhedged_position():
    buy = FakeExchange("buyx", fill_mode="partial:0.4")
    sell = FakeExchange("sellx", create_error=ccxt.InvalidOrder("bad"))
    out = _run(buy, sell)
    assert not out.ok
    assert out.needs_attention
    assert out.imbalance == pytest.approx(0.4)
    assert "UNHEDGED" in out.reason


def test_timeout_with_one_side_unfilled_cancels_and_reports_imbalance():
    buy = FakeExchange("buyx", fill_mode="fill")
    sell = FakeExchange("sellx", fill_mode="none")
    out = _run(buy, sell, timeout=0.2)
    assert not out.ok
    assert sell.cancelled
    assert out.imbalance == pytest.approx(1.0)
    assert out.needs_attention


def test_rejected_status_stops_early_instead_of_waiting_for_timeout():
    buy = FakeExchange("buyx", fill_mode="reject")  # e.g. post-only order that would have matched
    sell = FakeExchange("sellx", fill_mode="none")
    t0 = time.time()
    out = _run(buy, sell, timeout=5.0)
    assert time.time() - t0 < 2.0
    assert not out.ok
    assert sell.cancelled
    assert not out.needs_attention


def test_bybit_fill_is_detected():
    buy = FakeExchange("bybit")
    sell = FakeExchange("sellx")
    out = _run(buy, sell)
    assert out.ok, out.reason


def test_network_error_on_placement_recovers_order_by_client_id():
    buy = FakeExchange("buyx", create_error=ccxt.RequestTimeout("timed out"), create_error_but_placed=True)
    sell = FakeExchange("sellx")
    out = _run(buy, sell)
    assert out.ok, out.reason
    assert out.buy_order_id is not None
    assert any("found" in e for e in out.events)


def test_network_error_and_order_not_found_is_flagged():
    buy = FakeExchange("buyx", create_error=ccxt.RequestTimeout("timed out"))
    sell = FakeExchange("sellx", fill_mode="none")
    out = _run(buy, sell)
    assert not out.ok
    assert out.needs_attention  # we can't be sure the buy wasn't placed
    assert sell.cancelled


def test_order_placement_is_never_retried():
    buy = FakeExchange("buyx", create_error=ccxt.NetworkError("boom"))
    sell = FakeExchange("sellx", fill_mode="none")
    _run(buy, sell)
    assert buy.calls.get("create_order") == 1


def test_both_rejected():
    buy = FakeExchange("buyx", create_error=ccxt.InsufficientFunds("x"))
    sell = FakeExchange("sellx", create_error=ccxt.InsufficientFunds("y"))
    out = _run(buy, sell)
    assert not out.ok and out.imbalance == 0


def test_refuses_unapproved_plan():
    with pytest.raises(ValueError):
        execute_spot_arbitrage(
            ex_buy=FakeExchange("a"), ex_sell=FakeExchange("b"), plan=_plan(ok=False),
            timeout_seconds=0.1, poll_interval_seconds=0.01,
        )

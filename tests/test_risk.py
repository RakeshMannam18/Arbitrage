import ccxt
import pytest

from arbitrage.risk import RiskConfig, assess_spot_arbitrage
from tests.fakes import FakeExchange, book

SYM = "BTC/USDT"


def _pair(buy_kw=None, sell_kw=None, buy_book=None, sell_book=None):
    """Buy exchange asks 100.0, sell exchange bids 101.0 -> 100 bps gross, 80 bps net after 2x10 bps fees."""
    ex_buy = FakeExchange("buyx", books={SYM: buy_book or book(99.9, 100.0)}, **(buy_kw or {}))
    ex_sell = FakeExchange("sellx", books={SYM: sell_book or book(101.0, 101.1)}, **(sell_kw or {}))
    return ex_buy, ex_sell


def _assess(ex_buy, ex_sell, config=None, amount=None):
    return assess_spot_arbitrage(
        ex_buy=ex_buy,
        ex_sell=ex_sell,
        symbol=SYM,
        buy_exchange=ex_buy.id,
        sell_exchange=ex_sell.id,
        config=config or RiskConfig(min_net_bps=5, max_notional=500),
        amount_override=amount,
    )


def test_happy_path_sized_by_max_notional():
    plan = _assess(*_pair())
    assert plan.ok, plan.reason
    assert plan.est_net_bps == pytest.approx(80.0, abs=0.01)
    assert plan.notional <= 500 + 1e-9
    assert plan.amount == pytest.approx(5.0)  # 500 / 100
    assert plan.balances_checked


def test_amount_respects_the_coarser_step_of_both_exchanges():
    ex_buy, ex_sell = _pair(buy_kw={"step": 0.001}, sell_kw={"step": 0.01})
    plan = _assess(ex_buy, ex_sell, RiskConfig(max_notional=123.456))
    assert plan.ok, plan.reason
    # 123.456/100 = 1.23456 -> 1.234 on buy side, but sell side only accepts 0.01 steps -> 1.23
    assert plan.amount == pytest.approx(1.23)


def test_order_book_depth_caps_the_amount():
    ex_buy, ex_sell = _pair(buy_book=([[99.9, 5]], [[100.0, 0.05]]))
    plan = _assess(ex_buy, ex_sell)
    assert plan.ok, plan.reason
    assert plan.amount == pytest.approx(0.05)
    assert plan.depth_amount == pytest.approx(0.05)


def test_exchange_minimum_order_value_rejects():
    ex_buy, ex_sell = _pair(sell_kw={"min_cost": 1000})
    plan = _assess(ex_buy, ex_sell, RiskConfig(max_notional=50))
    assert not plan.ok
    assert "minimum" in plan.reason


def test_too_good_to_be_true_edge_is_rejected():
    ex_buy, ex_sell = _pair(sell_book=book(150.0, 150.1))  # +50% gap: almost certainly bad data
    plan = _assess(ex_buy, ex_sell)
    assert not plan.ok
    assert "safety limit" in plan.reason


def test_max_net_bps_zero_disables_the_guard():
    ex_buy, ex_sell = _pair(sell_book=book(150.0, 150.1))
    plan = _assess(ex_buy, ex_sell, RiskConfig(max_net_bps=0, max_notional=100))
    assert plan.ok, plan.reason


def test_fixed_amount_still_capped_by_max_notional():
    plan = _assess(*_pair(), config=RiskConfig(max_notional=100), amount=50)
    assert plan.ok, plan.reason
    assert plan.notional <= 100 + 1e-9
    assert any("reduced" in w for w in plan.warnings)


def test_fixed_amount_capped_by_balance():
    ex_buy, ex_sell = _pair(sell_kw={"balance": {"free": {"USDT": 0, "BTC": 0.3}}})
    plan = _assess(ex_buy, ex_sell, amount=2)
    assert plan.ok, plan.reason
    assert plan.amount <= 0.3


def test_buy_side_keeps_room_for_fees():
    ex_buy, ex_sell = _pair(buy_kw={"balance": {"free": {"USDT": 100.0, "BTC": 0}}})
    plan = _assess(ex_buy, ex_sell, RiskConfig(max_notional=1_000_000))
    assert plan.ok, plan.reason
    fee = plan.buy_fee_bps / 10_000
    assert plan.amount * plan.buy_price * (1 + fee) <= 100.0


def test_no_balance_rejects():
    ex_buy, ex_sell = _pair(buy_kw={"balance": {"free": {"USDT": 0}}})
    plan = _assess(ex_buy, ex_sell)
    assert not plan.ok
    assert "No free USDT" in plan.reason


def test_missing_keys_reject_auto_sizing_but_allow_fixed_amount_with_warning():
    err = ccxt.AuthenticationError('requires "apiKey" credential')
    ex_buy, ex_sell = _pair(buy_kw={"balance": err}, sell_kw={"balance": err})
    auto = _assess(ex_buy, ex_sell)
    assert not auto.ok and "API keys" in auto.reason

    fixed = _assess(ex_buy, ex_sell, amount=0.5)
    assert fixed.ok, fixed.reason
    assert not fixed.balances_checked
    assert any("not verified" in w for w in fixed.warnings)


def test_inactive_market_rejected():
    ex_buy, ex_sell = _pair(sell_kw={"active": False})
    plan = _assess(ex_buy, ex_sell)
    assert not plan.ok and "not an active spot market" in plan.reason


def test_below_min_edge_rejected():
    ex_buy, ex_sell = _pair(sell_book=book(100.2, 100.3))  # 20 bps gross, 0 net
    plan = _assess(ex_buy, ex_sell)
    assert not plan.ok


def test_same_exchange_rejected():
    ex = FakeExchange("x", books={SYM: book(99, 100)})
    plan = assess_spot_arbitrage(
        ex_buy=ex, ex_sell=ex, symbol=SYM, buy_exchange="x", sell_exchange="x", config=RiskConfig()
    )
    assert not plan.ok


def test_negative_fixed_amount_rejected():
    plan = _assess(*_pair(), amount=-1)
    assert not plan.ok

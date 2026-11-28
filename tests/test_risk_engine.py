from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from tests.conftest import ROOT
from trading_ai.risk.engine import Intent, MarketView, PortfolioView, RiskEngine
from trading_ai.risk.limits import RiskLimits, load_limits

LIMITS = load_limits(ROOT / "config" / "risk_limits.yaml")[0]

SYM = "BTC/USD"


def market(
    mid: float = 50_000.0, spread: float = 10.0, age: float = 1.0, close: float | None = None
) -> MarketView:
    return MarketView(
        SYM, mid - spread / 2, mid + spread / 2, close if close is not None else mid, age
    )


def pf(
    cash: float = 10_000.0, qty: float = 0.0, price: float = 50_000.0, **kw: object
) -> PortfolioView:
    base = dict(
        cash=cash,
        positions={SYM: qty} if qty else {},
        prices={SYM: price},
        peak_equity=cash + qty * price,
        day_start_equity=cash + qty * price,
        orders_last_hour=0,
    )
    base.update(kw)
    return PortfolioView(**base)  # type: ignore[arg-type]


def test_limits_are_frozen(limits: RiskLimits) -> None:
    with pytest.raises(ValidationError):
        limits.max_position_pct = 0.99  # type: ignore[misc]


def test_limits_reject_leverage_and_shorting(limits: RiskLimits) -> None:
    data = limits.model_dump()
    for bad in ({"allow_short": True}, {"allow_leverage": True}, {"max_gross_exposure_pct": 1.5}):
        with pytest.raises(ValidationError):
            RiskLimits.model_validate({**data, **bad})


def test_buy_capped_to_position_limit(limits: RiskLimits) -> None:
    d = RiskEngine(limits).evaluate(Intent(SYM, 0.9), pf(), market())
    assert d.side == "buy"
    assert d.outcome == "resized"
    # cap at max_order_notional (1500) which is below 25% of 10k = 2500
    assert d.notional <= limits.max_order_notional + 1e-6


def test_rejects_unknown_symbol(limits: RiskLimits) -> None:
    d = RiskEngine(limits).evaluate(Intent("DOGE/USD", 0.1), pf(), market())
    assert d.outcome == "rejected"


def test_rejects_stale_data(limits: RiskLimits) -> None:
    d = RiskEngine(limits).evaluate(
        Intent(SYM, 0.1), pf(), market(age=limits.max_data_age_seconds + 1)
    )
    assert d.outcome == "rejected" and "stale" in d.reasons[0]


def test_rejects_wide_spread_and_bad_price(limits: RiskLimits) -> None:
    eng = RiskEngine(limits)
    assert eng.evaluate(Intent(SYM, 0.1), pf(), market(spread=2000)).outcome == "rejected"
    assert eng.evaluate(Intent(SYM, 0.1), pf(), market(close=40_000)).outcome == "rejected"


def test_negative_target_never_shorts(limits: RiskLimits) -> None:
    d = RiskEngine(limits).evaluate(Intent(SYM, -0.5), pf(), market())
    assert d.side is None and d.outcome == "noop"


def test_nan_rejected(limits: RiskLimits) -> None:
    assert RiskEngine(limits).evaluate(Intent(SYM, math.nan), pf(), market()).outcome == "rejected"


def test_kill_switch_is_reduce_only(limits: RiskLimits) -> None:
    eng = RiskEngine(limits)
    assert eng.evaluate(Intent(SYM, 0.2), pf(kill_switch=True), market()).side is None
    d = eng.evaluate(Intent(SYM, 0.0), pf(cash=8000, qty=0.04, kill_switch=True), market())
    assert d.side == "sell" and d.quantity == pytest.approx(0.04)


def test_drawdown_triggers_halt(limits: RiskLimits) -> None:
    p = pf(cash=8000, peak_equity=10_000)  # 20% drawdown
    d = RiskEngine(limits).evaluate(Intent(SYM, 0.2), p, market())
    assert d.halt is not None
    assert d.side is None


def test_daily_loss_blocks_new_risk(limits: RiskLimits) -> None:
    p = pf(cash=9_600, day_start_equity=10_000, peak_equity=10_000)
    assert RiskEngine(limits).evaluate(Intent(SYM, 0.2), p, market()).side is None


def test_order_rate_limit(limits: RiskLimits) -> None:
    p = pf(orders_last_hour=limits.max_orders_per_hour)
    assert RiskEngine(limits).evaluate(Intent(SYM, 0.1), p, market()).outcome == "rejected"


def test_gross_exposure_cap(limits: RiskLimits) -> None:
    p = PortfolioView(
        cash=5_000,
        positions={"ETH/USD": 1.6667},
        prices={"ETH/USD": 3_000.0, SYM: 50_000},
        peak_equity=10_000,
        day_start_equity=10_000,
        orders_last_hour=0,
    )
    d = RiskEngine(limits).evaluate(Intent(SYM, 0.25), p, market())
    # ETH is ~50% of equity, gross cap is 50% -> no room for BTC
    assert d.side is None


@settings(max_examples=300, deadline=None)
@given(
    target=st.floats(-2, 2, allow_nan=False),
    cash=st.floats(0, 50_000),
    qty=st.floats(0, 1),
    mid=st.floats(1_000, 100_000),
)
def test_property_never_exceeds_limits(target: float, cash: float, qty: float, mid: float) -> None:
    limits = LIMITS
    p = pf(cash=cash, qty=qty, price=mid)
    d = RiskEngine(limits).evaluate(Intent(SYM, target), p, market(mid=mid, spread=mid * 0.0002))
    if d.side == "buy":
        assert d.notional <= limits.max_order_notional * 1.0001
        assert d.notional <= cash
        eq = p.equity
        assert (qty * mid + d.notional) / eq <= limits.max_position_pct + 1e-6 or d.notional < 1e-6
    if d.side == "sell":
        assert d.quantity <= qty + 1e-12

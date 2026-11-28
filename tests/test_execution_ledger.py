from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading_ai.execution.paper import PaperExecutor, SimFill
from trading_ai.portfolio.ledger import PositionState, apply_fill, scale_buy_to_cash

BIDS = [[99.0, 1.0], [98.0, 2.0], [97.0, 5.0]]
ASKS = [[101.0, 1.0], [102.0, 2.0], [103.0, 5.0]]


def test_buy_walks_book_with_fees() -> None:
    ex = PaperExecutor(fee_bps=10, extra_slippage_bps=0)
    f = ex.simulate_market_order("buy", 2.0, BIDS, ASKS)
    assert f is not None
    assert f.avg_price == pytest.approx((101 + 102) / 2)
    assert f.fee == pytest.approx(f.notional * 0.001)
    assert f.slippage_bps > 0 and not f.book_exhausted


def test_sell_walks_bids() -> None:
    f = PaperExecutor(0, 0).simulate_market_order("sell", 3.0, BIDS, ASKS)
    assert f is not None and f.avg_price == pytest.approx((99 + 98 * 2) / 3)


def test_book_exhaustion_penalised() -> None:
    f = PaperExecutor(0, 0).simulate_market_order("buy", 20.0, BIDS, ASKS)
    assert f is not None and f.book_exhausted and f.avg_price > 103 * 0.99


def test_zero_qty_no_fill() -> None:
    assert PaperExecutor(0, 0).simulate_market_order("buy", 0, BIDS, ASKS) is None


def test_cannot_oversell() -> None:
    fill = SimFill("sell", 2.0, 100.0, 200.0, 0.0, 0.0, False)
    with pytest.raises(ValueError):
        apply_fill(0.0, PositionState(1.0, 100.0), fill)


def test_cannot_overspend() -> None:
    fill = SimFill("buy", 2.0, 100.0, 200.0, 1.0, 0.0, False)
    with pytest.raises(ValueError):
        apply_fill(100.0, PositionState(), fill)
    scaled = scale_buy_to_cash(fill, 100.0)
    assert scaled is not None and scaled.notional + scaled.fee <= 100.0


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(st.sampled_from(["buy", "sell"]), st.floats(0.001, 2), st.floats(50, 150)),
        min_size=1,
        max_size=40,
    )
)
def test_ledger_invariant(trades: list[tuple[str, float, float]]) -> None:
    """cash + qty*avg_cost == start + realized, after any sequence of valid fills."""
    start = 1_000.0
    cash, pos = start, PositionState()
    for side, qty, price in trades:
        if side == "sell":
            qty = min(qty, pos.qty)
            if qty <= 0:
                continue
        notional = qty * price
        fill = SimFill(side, qty, price, notional, notional * 0.0026, 0.0, False)  # type: ignore[arg-type]
        if side == "buy":
            fill = scale_buy_to_cash(fill, cash)  # type: ignore[assignment]
            if fill is None or fill.qty <= 0:
                continue
        cash, pos, _ = apply_fill(cash, pos, fill)
        assert cash >= -1e-9
        assert pos.qty >= 0
        assert cash + pos.qty * pos.avg_price == pytest.approx(start + pos.realized_pnl, abs=1e-6)

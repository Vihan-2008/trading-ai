"""Signed positions for paper short selling: the ledger identity holds through every kind of fill."""

from __future__ import annotations

import pytest

from trading_ai.execution.paper import SimFill
from trading_ai.portfolio.ledger import PositionState
from trading_ai.portfolio.signed import apply_signed_fill, buying_power, effect_of


def _fill(side: str, qty: float, price: float, fee_bps: float = 10.0) -> SimFill:
    n = qty * price
    return SimFill(side, qty, price, n, n * fee_bps / 1e4, 0.0, False)  # type: ignore[arg-type]


def _identity(cash: float, pos: PositionState) -> float:
    return cash + pos.qty * pos.avg_price - pos.realized_pnl


@pytest.mark.parametrize("price_path", [[100, 90, 80], [100, 110, 130], [100, 100, 100]])
def test_identity_through_short_open_add_partial_and_full_cover(price_path: list[float]) -> None:
    cash, pos = 1000.0, PositionState()
    base = _identity(cash, pos)
    p0, p1, p2 = price_path
    for side, qty, px in [("sell", 2.0, p0), ("sell", 1.0, p1), ("buy", 1.5, p1), ("buy", 1.5, p2)]:
        cash, pos, _, _ = apply_signed_fill(cash, pos, _fill(side, qty, px))
        assert _identity(cash, pos) == pytest.approx(base)
    assert pos.qty == 0.0
    # a short gains when the price falls and loses when it rises
    if p2 < p0:
        assert pos.realized_pnl > 0
    elif p2 > p0:
        assert pos.realized_pnl < 0


def test_short_open_receives_proceeds_and_cover_pays() -> None:
    cash, pos, realized, eff = apply_signed_fill(1000.0, PositionState(), _fill("sell", 2.0, 100.0))
    assert eff == "open" and realized == 0.0
    assert pos.qty == -2.0 and pos.avg_price == pytest.approx((200 - 0.2) / 2)
    assert cash == pytest.approx(1000 + 199.8)
    equity = cash + pos.qty * 120.0  # marked at a higher price: the short has lost money
    assert equity < 1000
    cash, pos, realized, eff = apply_signed_fill(cash, pos, _fill("buy", 2.0, 120.0))
    assert eff == "close" and pos.qty == 0.0
    assert realized == pytest.approx(199.8 - 240.24)


def test_long_side_matches_the_v1_ledger() -> None:
    from trading_ai.portfolio.ledger import apply_fill

    cash, pos = 1000.0, PositionState()
    v1c, v1p = cash, PositionState()
    for side, qty, px in [("buy", 3.0, 100.0), ("buy", 1.0, 90.0), ("sell", 2.5, 110.0), ("sell", 1.5, 95.0)]:
        cash, pos, r2, _ = apply_signed_fill(cash, pos, _fill(side, qty, px))
        v1c, v1p, r1 = apply_fill(v1c, v1p, _fill(side, qty, px))
        assert (cash, pos.qty, pos.avg_price, r2) == pytest.approx((v1c, v1p.qty, v1p.avg_price, r1))


def test_never_crosses_zero_and_long_needs_cash() -> None:
    with pytest.raises(ValueError, match="cross zero"):
        apply_signed_fill(1000.0, PositionState(-1.0, 100.0), _fill("buy", 2.0, 100.0))
    with pytest.raises(ValueError, match="cross zero"):
        apply_signed_fill(1000.0, PositionState(1.0, 100.0), _fill("sell", 2.0, 100.0))
    with pytest.raises(ValueError, match="insufficient cash"):
        apply_signed_fill(50.0, PositionState(), _fill("buy", 1.0, 100.0))
    # buying back a short never needs cash
    cash, pos, _, _ = apply_signed_fill(10.0, PositionState(-1.0, 100.0), _fill("buy", 1.0, 150.0))
    assert cash < 0 and pos.qty == 0.0


def test_effect_and_buying_power() -> None:
    assert effect_of("buy", 0.0) == "open" and effect_of("buy", -1.0) == "close"
    assert effect_of("sell", 0.0) == "open" and effect_of("sell", 2.0) == "close"
    # long-only: buying power is the cash
    assert buying_power(400.0, 1000.0, 600.0) == 400.0
    # 250 sold short: cash 1250, equity 1000, gross 250 -> proceeds are not spendable
    assert buying_power(1250.0, 1000.0, 250.0) == 750.0

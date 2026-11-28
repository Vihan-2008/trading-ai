"""Pure accounting. Fees are folded into the cost basis on buys and deducted from proceeds on sells.

Invariant: cash + sum(qty * avg_price) == starting_cash + sum(realized_pnl)
"""

from __future__ import annotations

from dataclasses import dataclass

from trading_ai.execution.paper import SimFill

DUST = 1e-12


@dataclass
class PositionState:
    qty: float = 0.0
    avg_price: float = 0.0
    realized_pnl: float = 0.0


def apply_fill(
    cash: float, pos: PositionState, fill: SimFill
) -> tuple[float, PositionState, float]:
    """Return (new_cash, new_position, realized_pnl_of_this_fill)."""
    if fill.side == "buy":
        cost = fill.notional + fill.fee
        if cost > cash + 1e-9:
            raise ValueError(f"insufficient cash: need {cost:.2f}, have {cash:.2f}")
        new_qty = pos.qty + fill.qty
        new_avg = (pos.qty * pos.avg_price + cost) / new_qty
        return cash - cost, PositionState(new_qty, new_avg, pos.realized_pnl), 0.0

    if fill.qty > pos.qty + 1e-9:
        raise ValueError("cannot sell more than held (no shorting)")
    qty = min(fill.qty, pos.qty)
    proceeds = qty * fill.avg_price - fill.fee * (qty / fill.qty)
    realized = proceeds - qty * pos.avg_price
    new_qty = pos.qty - qty
    new_avg = pos.avg_price
    if new_qty <= DUST:
        new_qty, new_avg = 0.0, 0.0
    return cash + proceeds, PositionState(new_qty, new_avg, pos.realized_pnl + realized), realized


def scale_buy_to_cash(fill: SimFill, cash: float) -> SimFill | None:
    """If a simulated buy costs more than available cash, shrink it proportionally."""
    cost = fill.notional + fill.fee
    if cost <= cash:
        return fill
    if cash <= 0:
        return None
    f = (cash * 0.999) / cost
    return SimFill(
        fill.side,
        fill.qty * f,
        fill.avg_price,
        fill.notional * f,
        fill.fee * f,
        fill.slippage_bps,
        fill.book_exhausted,
    )

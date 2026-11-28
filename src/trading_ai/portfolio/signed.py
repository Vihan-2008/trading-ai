"""Accounting for v2 books with paper short selling. Pure functions, no I/O.

A position's quantity is signed: positive is held long, negative is held short. `avg_price` is always per unit
and positive: for a long, the cost per unit including fees; for a short, the money received per unit after
fees. With that convention the ledger identity of every book is unchanged:

    cash + sum(qty * avg_price) == net_contributed + realized_pnl

and the value of a book is cash + sum(qty * mark), so a short is a liability that grows when the price rises.

A fill either opens (adds to the position in its own direction) or closes (reduces it). It never crosses
zero: a book holds one direction per symbol, and turning a long into a short takes a close and a new entry.
(The v1 single account keeps using portfolio/ledger.py, which is long-only.)
"""

from __future__ import annotations

from typing import Literal

from trading_ai.execution.paper import SimFill
from trading_ai.portfolio.ledger import DUST, PositionState

Effect = Literal["open", "close"]


def effect_of(side: str, qty: float) -> Effect:
    """A buy opens unless a short is held; a sell closes unless nothing long is held (then it opens a short)."""
    if side == "buy":
        return "close" if qty < -DUST else "open"
    return "close" if qty > DUST else "open"


def apply_signed_fill(cash: float, pos: PositionState, fill: SimFill) -> tuple[float, PositionState, float, Effect]:
    """Return (new_cash, new_position, realized_pnl_of_this_fill, effect).

    Opening a long needs the cash; the caller checks buying power first. Closing never needs cash: a short is
    always bought back, even if that leaves cash below zero (the caller halts the book then)."""
    if fill.qty <= 0 or fill.notional < 0 or fill.fee < 0:
        raise ValueError("a fill needs a positive quantity and non-negative amounts")
    q = pos.qty
    effect = effect_of(fill.side, q)
    if fill.side == "buy" and effect == "open":  # open or add to a long
        cost = fill.notional + fill.fee
        if cost > cash + 1e-9:
            raise ValueError(f"insufficient cash: need {cost:.2f}, have {cash:.2f}")
        new_qty = q + fill.qty
        return cash - cost, PositionState(new_qty, (q * pos.avg_price + cost) / new_qty, pos.realized_pnl), 0.0, effect
    if fill.side == "sell" and effect == "open":  # open or add to a short
        proceeds = fill.notional - fill.fee
        held = -q
        new_avg = (held * pos.avg_price + proceeds) / (held + fill.qty)
        return cash + proceeds, PositionState(q - fill.qty, new_avg, pos.realized_pnl), 0.0, effect
    held = abs(q)
    if fill.qty > held * (1 + 1e-9) + DUST:
        raise ValueError(f"a {fill.side} of {fill.qty:g} would cross zero from {q:g}: close and re-enter instead")
    qty = min(fill.qty, held)
    share = qty / fill.qty
    if fill.side == "sell":  # close a long
        proceeds = qty * fill.avg_price - fill.fee * share
        realized = proceeds - qty * pos.avg_price
        new_cash, new_qty = cash + proceeds, q - qty
    else:  # buy back a short
        cost = qty * fill.avg_price + fill.fee * share
        realized = qty * pos.avg_price - cost
        new_cash, new_qty = cash - cost, q + qty
    new_avg = pos.avg_price
    if abs(new_qty) <= DUST:
        new_qty, new_avg = 0.0, 0.0
    return new_cash, PositionState(new_qty, new_avg, pos.realized_pnl + realized), realized, effect


def buying_power(cash: float, equity: float, gross: float) -> float:
    """Money available for new exposure without borrowing: the cash, but never more than equity minus what is
    already at work long or short. Short sale proceeds sit in cash yet are owed back, so they never count."""
    return max(0.0, min(cash, equity - gross))

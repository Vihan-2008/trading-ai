"""Rollback preflight: refuse to go back to an image that cannot see short positions or the Lab's paper sleeve.

Images built before paper short selling (commit 9f57fc2 and older) only count positions with qty > 0. Rolled back
while a book holds a short, they would ignore the short entirely: no stop, no buy-back, and equity computed as if
the money owed back were free cash. They also know nothing of lab books: a lab book holding money or positions
would have no owner to close it, and its pending Lab orders would be refused or, worse, misread. The same holds for
images from before Lab pair trades (commit PRE_PAIRS_COMMIT and older): they know no `lab_short:` limits and no
short leg in a lab book, so a rollback needs the lab book empty (Lab trading off for the market) and
deploy/rollback/pre-pairs-market_limits.yaml in place of config/market_limits.yaml. The check is read-only.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.models import Book, BookPosition, CashMovement, ModeConfig, PaperOrder

PRE_SHORT_COMMIT = "9f57fc2"
PRE_PAIRS_COMMIT = "67743ce"  # the last image without Lab pair trades
OPEN_STATUSES = ("pending", "claimed")


async def short_rollback_blockers(s: AsyncSession) -> list[str]:
    """Reasons a rollback to a pre-short image is unsafe now (empty list: safe)."""
    out: list[str] = []
    for p in (await s.execute(select(BookPosition).where(BookPosition.qty < 0))).scalars():
        out.append(f"{p.book_id} holds a short in {p.symbol} (qty {p.qty:g}): buy it back first")
    orders = (await s.execute(select(PaperOrder).where(PaperOrder.purpose == "entry_short",
                                                       PaperOrder.status.in_(OPEN_STATUSES)))).scalars()
    for o in orders:
        out.append(f"order {o.id} would sell {o.symbol} short in {o.book_id}: let it expire or cancel it first")
    # The old image forbids unknown settings; only an explicit "off" is stored (the default is left out).
    newest = select(ModeConfig.book_id, func.max(ModeConfig.version).label("v")).group_by(ModeConfig.book_id).subquery()
    rows = (await s.execute(select(ModeConfig).join(newest, (ModeConfig.book_id == newest.c.book_id)
                                                    & (ModeConfig.version == newest.c.v)))).scalars()
    for c in rows:
        if "short_selling" in (c.config or {}):
            out.append(f"{c.book_id} has 'Selling short: Off' saved, which the old image cannot read: set it back to "
                       "Auto (shorts are off in every market anyway) first")
    out += await lab_rollback_blockers(s)
    return out


async def lab_rollback_blockers(s: AsyncSession) -> list[str]:
    out: list[str] = []
    for b in (await s.execute(select(Book).where(Book.id.like("lab:%")))).scalars():
        if abs(b.cash) > 0.005:
            out.append(f"{b.id} still holds {b.cash:,.2f} {b.currency}: switch Lab trading off for {b.market} and wait "
                       "for the ledger to sweep it back")
    for p in (await s.execute(select(BookPosition).where(BookPosition.book_id.like("lab:%"),
                                                         BookPosition.qty != 0))).scalars():
        out.append(f"{p.book_id} holds {p.symbol} (qty {p.qty:g}): switch Lab trading off and let it close")
    orders = (await s.execute(select(PaperOrder).where(
        (PaperOrder.book_id.like("lab:%") | PaperOrder.purpose.like("lab_%")),
        PaperOrder.status.in_(OPEN_STATUSES)))).scalars()
    for o in orders:
        out.append(f"Lab order {o.id} ({o.side} {o.symbol} in {o.book_id}) is still open: let it finish first")
    for mv in (await s.execute(select(CashMovement).where(CashMovement.book_id.like("lab:%"),
                                                          CashMovement.status == "pending"))).scalars():
        out.append(f"cash movement {mv.id} for {mv.book_id} is still pending")
    return out


def report(blockers: list[str]) -> dict[str, Any]:
    return {"safe": not blockers, "pre_short_commit": PRE_SHORT_COMMIT, "pre_pairs_commit": PRE_PAIRS_COMMIT,
            "blockers": blockers}

"""Reset and Remove of a paper book: the owner's fresh start. Applied only by the ledger, in one transaction.

Reset: the book starts again from the money put in (cash = net contributed, its Lab sleeve's money folded back);
holdings are dropped without being sold, open orders and stop-losses are cancelled, its trades, results and
snapshots leave every view. Settings and status are kept.
Remove: the same, and the book row (and its Lab book) is deleted; its paper money leaves the totals. The same id
can be set up again and starts empty.

Nothing is deleted except position state: every other row moves to the archive id `~<control id>:<book id>`
(core/archive.py), so ids are never reused and the old records stay on the server. A reset or removal is never
applied while one of the book's orders is being filled (status "claimed"): the control waits for the next loop.
The fund layer's drawdown baseline is rescaled so that dropping a book's gain or loss never moves the brake.
Real money is not touched here, and is not halted: the executor marks what its real-money copy holds as kept, so the
emptied paper book never turns into real sells (docs/LIVE_RUNBOOK.md).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.archive import archive_id
from trading_ai.core.models import (
    Book,
    BookControl,
    BookPosition,
    BookSnapshot,
    BorrowCharge,
    CashMovement,
    Decision,
    FundState,
    LabFill,
    LabPosition,
    ModeConfig,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
    ScanTally,
)
from trading_ai.core.timeutil import utc_day
from trading_ai.modes.lab_sleeve import lab_book_id

if TYPE_CHECKING:
    from trading_ai.risk.ledger_service import LedgerService

RESET_ACTIONS = ("reset", "remove")
CONFIRM_WORD = {"reset": "RESET", "remove": "REMOVE"}
OPEN_DECISIONS = ("queued", "running", "deferred")
# Tables whose rows move to the archive id (book column, label in the effects).
ARCHIVED = ((PaperOrder, PaperOrder.book_id, "orders"), (PaperFill, PaperFill.book_id, "fills"),
            (ProtectiveOrder, ProtectiveOrder.book_id, "protective_orders"),
            (BorrowCharge, BorrowCharge.book_id, "borrow_charges"),
            (CashMovement, CashMovement.book_id, "cash_movements"),
            (BookSnapshot, BookSnapshot.book_id, "snapshots"), (ScanTally, ScanTally.book_id, "scan_tally"),
            (LabFill, LabFill.book_id, "lab_fills"))


async def apply_reset(svc: LedgerService, s: AsyncSession, ctl: BookControl, now: float) -> dict[str, Any]:
    """Effects of a reset/remove control. {"deferred": True} leaves it pending; {"rejected": True} refuses it."""
    book = await s.get(Book, ctl.book_id)
    if book is None:
        return {"rejected": True, "reason": "no such portfolio"}
    lab = await s.get(Book, lab_book_id(book.market)) if book.mode == "trading" else None
    books = [book] + ([lab] if lab is not None else [])
    ids = [b.id for b in books]
    if s.get_bind().dialect.name == "postgresql":  # the same per-book lock process_one takes before a fill
        await s.execute(select(Book.id).where(Book.id.in_(ids)).order_by(Book.id).with_for_update())
    claimed = (await s.execute(select(func.count(PaperOrder.id)).where(
        PaperOrder.book_id.in_(ids), PaperOrder.status == "claimed"))).scalar() or 0
    if claimed:
        return {"deferred": True}

    # The market's fund figures before, to keep its drawdown brake where it is.
    market_books = [b for b in [await s.get(Book, f"investing:{book.market}"), await s.get(Book, f"trading:{book.market}"),
                                await s.get(Book, lab_book_id(book.market))] if b is not None]
    states = {b.id: await svc.book_state(s, b, now) for b in market_books}
    for b in books:
        states.setdefault(b.id, await svc.book_state(s, b, now))
    nav_before = sum(states[b.id]["equity"] for b in market_books)
    contributed_before = sum(b.net_contributed for b in market_books)

    effects: dict[str, Any] = {"action": ctl.action, "from": book.status, "archive": {}, "before": {}, "rows": {}}
    for b in books:
        st = states[b.id]
        effects["before"][b.id] = {
            "cash": round(b.cash, 6), "net_contributed": round(b.net_contributed, 6),
            "realized_pnl": round(b.realized_pnl, 6), "fees_paid": round(b.fees_paid, 6),
            "equity": round(st["equity"], 6), "stale_marks": st["stale"],
            "holdings": [{"symbol": p["symbol"], "qty": p["qty"], "avg_price": p["avg_price"], "mark": p["mark"]}
                         for p in st["positions"]]}
    equity_before = sum(states[b.id]["equity"] for b in books)
    put_in = sum(b.net_contributed for b in books)

    for b in books:
        arch = archive_id(ctl.id, b.id)
        effects["archive"][b.id] = arch
        rows: dict[str, int] = {}
        # Open work ends first, so nothing acts on it after it moves.
        res = await s.execute(update(PaperOrder).where(PaperOrder.book_id == b.id, PaperOrder.status == "pending")
                              .values(status="cancelled", status_reason=f"portfolio {ctl.action} by owner",
                                      processed_at=now))
        rows["orders_cancelled"] = res.rowcount  # type: ignore[attr-defined]
        res = await s.execute(update(ProtectiveOrder).where(ProtectiveOrder.book_id == b.id,
                                                            ProtectiveOrder.status.in_(("active", "triggered")))
                              .values(status="cancelled"))
        rows["protective_cancelled"] = res.rowcount  # type: ignore[attr-defined]
        rows["movements_rejected"] = await _reject_pending_movements(s, b.id, ctl.action, now)
        res = await s.execute(update(Decision).where(Decision.book_id == b.id, Decision.status.in_(OPEN_DECISIONS))
                              .values(status="expired", expires_at=now))
        rows["decisions_expired"] = res.rowcount  # type: ignore[attr-defined]
        # History moves to the archive id (ids kept).
        for model, col, label in ARCHIVED:
            res = await s.execute(update(model).where(col == b.id).values(book_id=arch))
            rows[label] = res.rowcount  # type: ignore[attr-defined]
        res = await s.execute(update(Decision).where(Decision.book_id == b.id).values(
            book_id=arch, event_key=literal(f"{arch}|") + Decision.event_key))
        rows["decisions"] = res.rowcount  # type: ignore[attr-defined]
        if ctl.action == "remove" or b is lab:
            res = await s.execute(update(ModeConfig).where(ModeConfig.book_id == b.id).values(book_id=arch))
            rows["settings_versions"] = res.rowcount  # type: ignore[attr-defined]
        res = await s.execute(delete(BookPosition).where(BookPosition.book_id == b.id))
        rows["positions_dropped"] = res.rowcount  # type: ignore[attr-defined]
        await s.execute(delete(LabPosition).where(LabPosition.book_id == b.id))
        effects["rows"][b.id] = rows

    if lab is not None:
        await s.delete(lab)
    if ctl.action == "remove":
        await s.delete(book)
        equity_after, contributed_after = 0.0, 0.0
        effects["to"] = "removed"
    else:
        x = max(0.0, put_in)
        book.cash = book.net_contributed = x
        book.realized_pnl = book.fees_paid = 0.0
        book.peak_equity = book.day_start_equity = book.day_start_contributed = x
        book.day, book.halted_reason, book.created_at, book.updated_at = utc_day(now), None, now, now
        s.add(CashMovement(idempotency_key=f"reset:{ctl.id}:{book.id}", book_id=book.id, kind="reset_opening",
                           amount=x, status="applied", reason="portfolio reset: starts again from the money put in",
                           requested_by="user", requested_at=now, applied_at=now))
        equity_after, contributed_after = x, x
        effects["cash_after"] = round(x, 6)
        effects["to"] = book.status
    await s.flush()
    effects["fund"] = await _rebase_fund(s, book.market, nav_before, nav_before - equity_before + equity_after,
                                         contributed_before - put_in + contributed_after)
    return effects


async def _reject_pending_movements(s: AsyncSession, book_id: str, action: str, now: float) -> int:
    """Pending contributions, removals and transfers of the book are refused, both legs of a transfer."""
    pending = list((await s.execute(select(CashMovement).where(
        CashMovement.book_id == book_id, CashMovement.status == "pending"))).scalars())
    tids = {m.transfer_id for m in pending if m.transfer_id}
    if tids:
        pending += [m for m in (await s.execute(select(CashMovement).where(
            CashMovement.transfer_id.in_(tids), CashMovement.status == "pending"))).scalars() if m not in pending]
    for m in pending:
        m.status, m.reason, m.applied_at = "rejected", f"portfolio {action}", now
    return len(pending)


async def _rebase_fund(s: AsyncSession, market: str, nav_before: float, nav_after: float,
                       contributed_after: float) -> dict[str, Any] | None:
    """Keep the market's drawdown (nav / peak) as it was: a reset or removal is neither a gain nor a loss."""
    fs = await s.get(FundState, market)
    if fs is None:
        return None
    before = {"peak_nav": fs.peak_nav, "last_net_contributed": fs.last_net_contributed}
    if nav_before > 0 and nav_after > 0:
        fs.peak_nav = fs.peak_nav * nav_after / nav_before
    else:
        fs.peak_nav = max(0.0, nav_after)
    fs.last_net_contributed = contributed_after
    return {"before": before, "peak_nav": fs.peak_nav, "last_net_contributed": fs.last_net_contributed}

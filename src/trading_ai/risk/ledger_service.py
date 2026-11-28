"""Ledger service for v2 books: the only code that changes balances, positions and fills.

One loop step:
  1. apply user controls (enable / pause / resume / disable / reset halt / assign legacy, and the owner's
     reset or removal of a paper book, which archives its rows: risk/book_reset.py)
  2. apply pending cash movements (allocations, contributions, transfers incl. FX)
  3. watch protective exits (stop / target / time) and queue reduce-only exit orders
  4. process pending orders: claim -> deterministic checks -> simulated fill -> ledger, ONE transaction
  5. mark books to market, roll the day, record snapshots, halt trading books on drawdown

Paper short selling (trading books, where market_limits.yaml switches it on): positions are signed, a short
has a negative quantity, and its exits are reduce-only buys. Borrowing what is held short is charged hourly,
once per period (UNIQUE(book_id, symbol, period_end) on borrow_charges).

Exactly-once fills:
  * an order is claimed with a conditional UPDATE (status pending -> claimed); a second worker's
    UPDATE matches no row and skips it;
  * the fill row has UNIQUE(order_id), so even a racing duplicate insert fails and rolls back;
  * the claim, fill, ledger change and order status commit together, so a crash before commit
    leaves the order pending and untouched, and a crash after commit leaves it filled.
"""

from __future__ import annotations

import logging
import math
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.archive import is_archived
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    Account,
    Book,
    BookControl,
    BookPosition,
    BookSnapshot,
    BorrowCharge,
    Candle,
    CashMovement,
    CorporateAction,
    FxRate,
    Instrument,
    LabPosition,
    MarketSnapshot,
    MigrationReport,
    ModeConfig,
    OrderIntent,
    PaperFill,
    PaperOrder,
    Position,
    ProtectiveOrder,
    Quote,
)
from trading_ai.core.ops import (
    KILL_SWITCH,
    TRADING_PAUSED,
    flag_active,
    get_state,
    report_incident,
    set_state,
)
from trading_ai.core.timeutil import now_ts, utc_day
from trading_ai.execution.paper import PaperExecutor, SimFill, price_from_close, price_from_quote
from trading_ai.markets.catalog import (
    CATALOG,
    first_close_session,
    is_live_book_id,
    market_of,
    session_open,
    split_book,
)
from trading_ai.markets.fees import FeeSchedules, fees_for
from trading_ai.modes.lab_sleeve import is_lab_book, lab_book_id, trading_book_of
from trading_ai.portfolio.ledger import DUST, PositionState
from trading_ai.portfolio.signed import apply_signed_fill, buying_power, effect_of
from trading_ai.risk.book_reset import RESET_ACTIONS, apply_reset
from trading_ai.risk.fund_ledger import FundLedger, risk_mult
from trading_ai.risk.lab_ledger import LabLedger
from trading_ai.risk.limits import RiskLimits, ShortLimits
from trading_ai.risk.mode_engine import (
    SHORT_ENTRY,
    STOCK_GAP,
    BookView,
    OrderDecision,
    OrderView,
    PriceView,
    evaluate_order,
)

log = logging.getLogger(__name__)
SERVICE = "risk"
LIVE_REFUSED = "real-money books are not paper books; the paper ledger refuses them"
LEGACY_MIGRATED = "legacy_migrated"
RECHECK_DEFERRED_S = 10.0
STALE_MARK_S = {"crypto": 600.0, "us": 4 * 86400.0, "in": 5 * 86400.0}
BORROW_PERIOD_S = 3600.0
FaultHook = Callable[[str], None]


@dataclass
class _Views:
    first_seen: float
    eligible: tuple[bool, str]
    pv: PriceView
    raw_book: Any
    bp: BookPosition | None
    st: dict[str, Any]
    cfg: dict[str, Any] | None
    bv: BookView
    ov: OrderView


def _user_limits(cfg: dict[str, Any] | None) -> dict[str, float]:
    if not cfg:
        return {}
    keys = ["max_position_pct", "max_exposure_pct", "max_daily_loss_pct", "cash_reserve_pct"]
    if cfg.get("limits_mode", "auto") == "custom":  # auto: order sizes scale with the book (hard limits)
        keys.append("max_order_notional")
    return {k: float(cfg[k]) for k in keys if k in cfg}


class LedgerService:
    def __init__(
        self,
        cfg: AppConfig,
        sf: SessionFactory,
        limits: RiskLimits,
        limits_hash: str,
        fees: FeeSchedules,
        *,
        worker_id: str | None = None,
        fault: FaultHook | None = None,
        clock: Callable[[], float] = now_ts,
    ) -> None:
        self.cfg = cfg
        self.sf = sf
        self.limits = limits
        self.limits_hash = limits_hash
        self.fees = fees
        self.executor = PaperExecutor(cfg.execution.taker_fee_bps, cfg.execution.extra_slippage_bps)
        self.worker_id = worker_id or f"ledger-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._fault = fault or (lambda _point: None)
        self.now = clock
        self._last_snapshot = 0.0
        self.lab = LabLedger(self)
        self.fund = FundLedger(self)

    # ------------------------------------------------------------------ helpers
    async def active_config(self, s: AsyncSession, book_id: str) -> dict[str, Any] | None:
        row = (
            await s.execute(
                select(ModeConfig).where(ModeConfig.book_id == book_id).order_by(ModeConfig.version.desc()).limit(1)
            )
        ).scalars().first()
        return dict(row.config) if row else None

    async def price_view(self, s: AsyncSession, symbol: str, now: float) -> tuple[PriceView, Any]:
        """(price view, raw order book or None). Never synthesises a price."""
        market = market_of(symbol)
        if market == "crypto":
            snap = await s.get(MarketSnapshot, symbol)
            last_close = (
                await s.execute(
                    select(Candle.close)
                    .where(Candle.symbol == symbol, Candle.interval_min == self.cfg.market_data.candle_interval_minutes)
                    .order_by(Candle.ts.desc()).limit(1)
                )
            ).scalar()
            if snap is None:
                return PriceView("none", None, None, None, None), None
            return (
                PriceView("book", snap.bid, snap.ask, snap.last, snap.ts,
                          last_close=float(last_close) if last_close else None),
                (snap.bids, snap.asks),
            )
        q = await s.get(Quote, symbol)
        if q is None:
            return PriceView("none", None, None, None, None, session_open=session_open(market, now)), None
        if market == "in" or q.kind == "official_close":
            return PriceView("official_close", None, None, q.last, q.ts, session_date=q.session_date,
                             session_open=session_open(market, now)), None
        prev = (await s.execute(select(Candle.close).where(
            Candle.symbol == symbol, Candle.interval_min == 1440, Candle.ts < now - 6 * 3600)
            .order_by(Candle.ts.desc()).limit(1))).scalar()
        return PriceView(q.kind, q.bid, q.ask, q.last, q.ts, session_open=session_open(market, now),
                         last_close=float(prev) if prev else None), None

    async def mark(self, s: AsyncSession, symbol: str, now: float, fallback: float) -> tuple[float, bool, str]:
        """(mark price, stale?, source) for valuation. Falls back to cost basis, flagged stale."""
        pv, _ = await self.price_view(s, symbol, now)
        m = pv.mid
        if m is None or pv.observed_ts is None:
            return fallback, True, "cost_basis(no price)"
        stale = now - pv.observed_ts > STALE_MARK_S[market_of(symbol)]
        return float(m), stale, pv.source

    async def book_state(self, s: AsyncSession, book: Book, now: float) -> dict[str, Any]:
        rows = list((await s.execute(select(BookPosition).where(BookPosition.book_id == book.id))).scalars())
        positions = []
        mv = gross = short = 0.0
        stale = 0
        for p in rows:
            if abs(p.qty) <= DUST:
                continue
            mk, is_stale, src = await self.mark(s, p.symbol, now, p.avg_price)
            stale += int(is_stale)
            val = p.qty * mk  # negative for a short: money owed back at today's price
            mv += val
            gross += abs(val)
            short += max(0.0, -val)
            positions.append({"symbol": p.symbol, "qty": p.qty, "avg_price": p.avg_price, "mark": mk,
                              "mark_source": src, "stale": is_stale, "value": val,
                              "side": "short" if p.qty < 0 else "long",
                              "unrealized": p.qty * (mk - p.avg_price), "realized": p.realized_pnl})
        equity = book.cash + mv
        return {"equity": equity, "positions_value": mv, "gross": gross, "short_value": short,
                "buying_power": buying_power(book.cash, equity, gross), "positions": positions, "stale": stale}

    # ------------------------------------------------------------------ 1. controls
    async def ensure_book(self, s: AsyncSession, bid: str, now: float) -> Book:
        if is_live_book_id(bid):
            raise ValueError(f"{bid} is a real-money book id; the paper ledger does not handle it")
        book = await s.get(Book, bid)
        if book is None:
            if is_lab_book(bid):  # created only by Lab funding (risk/lab_ledger.py); callers check first
                raise ValueError(f"{bid} is created only by Lab funding")
            mode, market = split_book(bid)
            book = Book(id=bid, mode=mode, market=market, currency=CATALOG[market].currency,
                        status="active", cash=0.0, net_contributed=0.0, realized_pnl=0.0, fees_paid=0.0,
                        peak_equity=0.0, day=utc_day(now), day_start_equity=0.0, day_start_contributed=0.0,
                        created_at=now, updated_at=now)
            s.add(book)
            await s.flush()
        return book

    async def apply_controls(self) -> int:
        n = 0
        async with self.sf() as s:
            ids = list((await s.execute(
                select(BookControl.id).where(BookControl.status == "pending").order_by(BookControl.id)
            )).scalars())
        for cid in ids:
            async with self.sf() as s:
                ctl = await s.get(BookControl, cid)
                if ctl is None or ctl.status != "pending":
                    continue
                now = self.now()
                effects = await self._apply_control(s, ctl, now)
                if effects.get("deferred"):  # a reset/remove waits while one of the book's orders is being filled
                    await s.rollback()
                    continue
                ctl.status = "rejected" if effects.get("rejected") else "applied"
                ctl.applied_at, ctl.effects = now, effects
                await s.commit()
                n += 1
        return n

    async def _apply_control(self, s: AsyncSession, ctl: BookControl, now: float) -> dict[str, Any]:
        if is_live_book_id(ctl.book_id):
            return {"rejected": True, "reason": LIVE_REFUSED}
        if is_lab_book(ctl.book_id):
            return {"rejected": True, "reason": "a lab book follows its trading book: control that one"}
        if ctl.action == "assign_legacy":
            return await self._assign_legacy(s, ctl.book_id, now)
        if ctl.action in RESET_ACTIONS:
            return await apply_reset(self, s, ctl, now)
        book = await s.get(Book, ctl.book_id)
        if book is None:
            # Only setup's "enable" creates a book, and only one with saved settings: a removed book's settings
            # moved to its archive id, so it stays removed until it is set up again.
            has_config = (await s.execute(select(ModeConfig.version).where(
                ModeConfig.book_id == ctl.book_id).limit(1))).first() is not None
            if ctl.action != "enable" or not has_config:
                return {"rejected": True, "reason": "no such portfolio"}
            book = await self.ensure_book(s, ctl.book_id, now)
        effects: dict[str, Any] = {"from": book.status}
        if ctl.action in ("enable", "resume"):
            book.status = "active"
        elif ctl.action in ("pause", "disable"):
            book.status = "paused" if ctl.action == "pause" else "disabled"
            # Pending entries/purchases are cancelled; reduce-only exits are kept.
            res = await s.execute(
                update(PaperOrder)
                .where(PaperOrder.book_id == book.id, PaperOrder.status == "pending",
                       PaperOrder.reduce_only.is_(False))
                .values(status="cancelled", status_reason=f"book {book.status} by user", processed_at=now)
            )
            effects["cancelled_orders"] = res.rowcount  # type: ignore[attr-defined]
            effects["protective_orders_kept"] = (await s.execute(
                select(func.count(ProtectiveOrder.id)).where(ProtectiveOrder.book_id == book.id,
                                                             ProtectiveOrder.status == "active")
            )).scalar() or 0
            if ctl.flatten:
                effects["flatten_orders"] = await self._flatten(s, book, now, ctl.id)
                lab = await s.get(Book, lab_book_id(book.market)) if book.mode == "trading" else None
                if lab is not None:  # closing the trading book closes the market's Lab holdings too
                    effects["lab_flatten_orders"] = await self._flatten(s, lab, now, ctl.id)
        elif ctl.action == "reset_halt":
            st = await self.book_state(s, book, now)
            book.halted_reason = None
            book.peak_equity = st["equity"]
            effects["peak_reset_to"] = st["equity"]
            lab = await s.get(Book, lab_book_id(book.market)) if book.mode == "trading" else None
            if lab is not None and lab.halted_reason:  # the Lab loss cap is reset with its trading book
                effects["lab_halt_cleared"] = lab.halted_reason
                lab.halted_reason, lab.peak_equity, lab.updated_at = None, (await self.book_state(s, lab, now))["equity"], now
        else:
            return {"rejected": True, "reason": f"unknown action {ctl.action}"}
        effects["to"] = book.status
        book.updated_at = now
        return effects

    async def _flatten(self, s: AsyncSession, book: Book, now: float, ctl_id: int) -> int:
        n = 0
        for p in (await s.execute(select(BookPosition).where(BookPosition.book_id == book.id,
                                                             BookPosition.qty != 0))).scalars():
            s.add(PaperOrder(
                idempotency_key=f"flatten:{ctl_id}:{book.id}:{p.symbol}", book_id=book.id, symbol=p.symbol,
                side="sell" if p.qty > 0 else "buy", purpose="exit_flatten", qty=None, reduce_only=True, status="pending",
                created_by="user", created_at=now, conditions={},
            ))
            n += 1
        return n

    async def _assign_legacy(self, s: AsyncSession, bid: str, now: float) -> dict[str, Any]:
        """Move the pre-upgrade single account into a crypto book. Legacy rows stay untouched."""
        if (await get_state(s, LEGACY_MIGRATED) or {}).get("active"):
            return {"rejected": True, "reason": "legacy account already migrated"}
        mode, market = split_book(bid)
        if market != "crypto":
            return {"rejected": True, "reason": "the legacy account held crypto; assign it to a crypto book"}
        rep = (await s.execute(
            select(MigrationReport).where(MigrationReport.kind == "legacy_account").order_by(MigrationReport.id)
        )).scalars().first()
        acct = await s.get(Account, 1)
        if rep is None or acct is None:
            return {"rejected": True, "reason": "no legacy account found"}
        book = await self.ensure_book(s, bid, now)
        positions = [p for p in (await s.execute(select(Position))).scalars() if p.qty > 0]
        book.cash += acct.cash
        book.net_contributed += acct.starting_cash
        realized = sum(p.realized_pnl for p in (await s.execute(select(Position))).scalars())
        book.realized_pnl += realized
        for p in positions:
            bp = await s.get(BookPosition, (bid, p.symbol))
            if bp is None:
                bp = BookPosition(book_id=bid, symbol=p.symbol, qty=0.0, avg_price=0.0, realized_pnl=0.0,
                                  opened_at=now, updated_at=now)
                s.add(bp)
            new_qty = bp.qty + p.qty
            bp.avg_price = (bp.qty * bp.avg_price + p.qty * p.avg_price) / new_qty
            bp.qty, bp.realized_pnl, bp.updated_at = new_qty, bp.realized_pnl + p.realized_pnl, now
        s.add(CashMovement(
            idempotency_key=f"legacy:{rep.id}", book_id=bid, kind="migration_opening", amount=acct.cash,
            status="applied", reason="legacy single-account cash; positions moved at cost basis",
            requested_by="migration", requested_at=now, applied_at=now,
        ))
        # Cancel legacy pending intents: the legacy loop stops after this point.
        await s.execute(update(OrderIntent).where(OrderIntent.status == "pending")
                        .values(status="cancel_migrate", processed_at=now))
        await s.flush()
        st = await self.book_state(s, book, now)
        cost = sum(p.qty * p.avg_price for p in positions)
        after = {
            "book": bid, "cash": acct.cash, "positions_cost_basis": cost,
            "net_contributed": acct.starting_cash, "realized": realized,
            "equity_marked_now": st["equity"],
            "legacy_equity_marked_now": None,
        }
        legacy_mv = 0.0
        for p in positions:
            legacy_mv += p.qty * (await self.mark(s, p.symbol, now, p.avg_price))[0]
        after["legacy_equity_marked_now"] = acct.cash + legacy_mv
        # Reconciliation on the ledger identity (independent of price moves since the snapshot):
        before_identity = rep.before.get("cash", 0.0) + rep.before.get("positions_cost_basis", 0.0)
        diff = (acct.cash + cost) - before_identity
        book.day, book.day_start_equity = utc_day(now), st["equity"]
        book.day_start_contributed = book.net_contributed
        book.peak_equity = max(book.peak_equity, st["equity"])
        rep.after, rep.status, rep.assigned_book = after, "assigned", bid
        rep.difference, rep.reconciled = diff, abs(diff) < 1e-6
        await set_state(s, LEGACY_MIGRATED, {"active": True, "book": bid, "ts": now}, SERVICE)
        if mode == "trading":
            await self._protect_migrated(s, bid, positions, now)
        return {"assigned_to": bid, "reconciled": rep.reconciled, "difference": diff,
                "positions": len(positions)}

    async def _protect_migrated(self, s: AsyncSession, bid: str, positions: list[Position], now: float) -> None:
        cfg = await self.active_config(s, bid) or {}
        stop_pct = self.limits.stop_loss_pct
        for p in positions:
            fid = -abs(hash((bid, p.symbol))) % 10_000_000  # synthetic, negative: not a real fill
            s.add(ProtectiveOrder(book_id=bid, symbol=p.symbol, kind="stop",
                                  trigger_price=p.avg_price * (1 - stop_pct), entry_fill_id=-fid - 1,
                                  status="active", created_at=now))
            hold = float((cfg.get("exits") or {}).get("max_hold_hours", 0) or 0)
            if hold:
                s.add(ProtectiveOrder(book_id=bid, symbol=p.symbol, kind="time", expires_at=now + hold * 3600,
                                      entry_fill_id=-fid - 1, status="active", created_at=now))

    # ------------------------------------------------------------------ 2. cash movements
    async def apply_cash_movements(self) -> int:
        n = 0
        async with self.sf() as s:
            rows = list((await s.execute(
                select(CashMovement).where(CashMovement.status == "pending").order_by(CashMovement.id)
            )).scalars())
        done_transfers: set[str] = set()
        for row in rows:
            if row.transfer_id and row.transfer_id in done_transfers:
                continue
            async with self.sf() as s:
                now = self.now()
                if row.transfer_id:
                    legs = list((await s.execute(select(CashMovement).where(
                        CashMovement.transfer_id == row.transfer_id, CashMovement.status == "pending"))).scalars())
                    await self._apply_transfer(s, legs, now)
                    done_transfers.add(row.transfer_id)
                else:
                    mv = await s.get(CashMovement, row.id)
                    if mv is None or mv.status != "pending":
                        continue
                    if is_live_book_id(mv.book_id):
                        mv.status, mv.reason, mv.applied_at = "rejected", LIVE_REFUSED, now
                        await s.commit()
                        continue
                    if is_lab_book(mv.book_id):
                        mv.status, mv.reason, mv.applied_at = "rejected", "only the ledger funds a lab book", now
                        await s.commit()
                        continue
                    if mv.kind != "initial_allocation" and await s.get(Book, mv.book_id) is None:
                        # only setup creates a book: money for a removed (or never set up) book is refused
                        mv.status, mv.reason, mv.applied_at = "rejected", "no such portfolio", now
                        await s.commit()
                        continue
                    book = await self.ensure_book(s, mv.book_id, now)
                    free =(await self.book_state(s, book, now))["buying_power"] if mv.amount < 0 else 0.0
                    if mv.amount < 0 and free + mv.amount < -1e-9:
                        mv.status, mv.reason = "rejected", ("insufficient cash" if free >= book.cash - 1e-9 else
                                                            "insufficient cash (money from short sales is owed back)")
                    else:
                        book.cash += mv.amount
                        book.net_contributed += mv.amount
                        book.peak_equity += mv.amount  # flows shift the drawdown baseline too
                        book.updated_at = now
                        mv.status = "applied"
                    mv.applied_at = now
                await s.commit()
                n += 1
        return n

    async def _apply_transfer(self, s: AsyncSession, legs: list[CashMovement], now: float) -> None:
        out = [m for m in legs if m.kind == "transfer_out"]
        inn = [m for m in legs if m.kind == "transfer_in"]
        if len(out) != 1 or len(inn) != 1:
            for m in legs:
                m.status, m.reason, m.applied_at = "rejected", "malformed transfer", now
            return
        if is_live_book_id(out[0].book_id) or is_live_book_id(inn[0].book_id):
            for m in legs:
                m.status, m.reason, m.applied_at = "rejected", LIVE_REFUSED, now
            return
        if is_lab_book(out[0].book_id) or is_lab_book(inn[0].book_id):
            for m in legs:
                m.status, m.reason, m.applied_at = "rejected", "only the ledger funds a lab book", now
            return
        if await s.get(Book, out[0].book_id) is None or await s.get(Book, inn[0].book_id) is None:
            for m in legs:
                m.status, m.reason, m.applied_at = "rejected", "no such portfolio", now
            return
        src = await self.ensure_book(s, out[0].book_id, now)
        dst = await self.ensure_book(s, inn[0].book_id, now)
        amt = -out[0].amount
        if amt <= 0 or (await self.book_state(s, src, now))["buying_power"] < amt - 1e-9:
            for m in legs:
                m.status, m.reason, m.applied_at = "rejected", "insufficient cash in source book", now
            return
        credit = amt
        if src.currency != dst.currency:
            pair = "USDINR"
            fx = (await s.execute(select(FxRate).where(FxRate.pair == pair).order_by(FxRate.date.desc()).limit(1))
                  ).scalars().first()
            if fx is None:
                for m in legs:
                    m.status, m.reason, m.applied_at = "rejected", "no FX reference rate available", now
                return
            spread = float((inn[0].fx or {}).get("spread_bps", 25)) / 1e4
            rate = fx.rate if src.currency == "USD" else 1 / fx.rate
            credit = amt * rate * (1 - spread)
            inn[0].fx = {"pair": pair, "reference": fx.rate, "date": fx.date, "source": fx.source,
                         "spread_bps": spread * 1e4, "applied_rate": rate * (1 - spread)}
        src.cash -= amt
        src.net_contributed -= amt
        src.peak_equity -= amt
        dst.cash += credit
        dst.net_contributed += credit
        dst.peak_equity += credit
        inn[0].amount = credit
        for m in legs:
            m.status, m.applied_at = "applied", now
        src.updated_at = dst.updated_at = now

    # ------------------------------------------------------------------ 2b. corporate actions
    async def apply_corporate_actions(self) -> int:
        """Splits scale qty up and cost basis down (value unchanged); dividends credit cash and count as
        realized income. Applied once per action (applied_at), only to positions opened before the
        ex-date. 'suspect' rows are never applied: they block new buys until reviewed."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        n = 0
        async with self.sf() as s:
            now = self.now()
            rows = list((await s.execute(select(CorporateAction).where(
                CorporateAction.applied_at.is_(None), CorporateAction.kind.in_(("split", "dividend"))))).scalars())
            for ca in rows:
                market = market_of(ca.symbol)
                tz = ZoneInfo(CATALOG[market].tz)
                ex_start = datetime.fromisoformat(ca.ex_date).replace(tzinfo=tz).timestamp()
                if now < ex_start:
                    continue
                touched = []
                for bp in (await s.execute(select(BookPosition).where(BookPosition.symbol == ca.symbol,
                                                                      BookPosition.qty != 0))).scalars():
                    book = await s.get(Book, bp.book_id)
                    if book is None:
                        continue
                    # Quantity held at the ex-date = current qty minus the net of fills since then (those
                    # already traded at post-split prices and must not be split again).
                    after = (await s.execute(select(PaperFill.side, PaperFill.qty).where(
                        PaperFill.book_id == bp.book_id, PaperFill.symbol == ca.symbol,
                        PaperFill.ts >= ex_start))).all()
                    since = sum(q if sd == "buy" else -q for sd, q in after)
                    # signed: a short held at the ex-date is split too, and pays the dividend
                    held_at_ex = max(0.0, bp.qty - since) if bp.qty > 0 else min(0.0, bp.qty - since)
                    if ca.kind == "split" and ca.value > 0:
                        cost = bp.qty * bp.avg_price
                        new_qty = held_at_ex * ca.value + (bp.qty - held_at_ex)
                        bp.qty, bp.avg_price = new_qty, (cost / new_qty if abs(new_qty) > DUST else 0.0)
                        await s.execute(update(ProtectiveOrder).where(
                            ProtectiveOrder.book_id == bp.book_id, ProtectiveOrder.symbol == ca.symbol,
                            ProtectiveOrder.status == "active", ProtectiveOrder.trigger_price.is_not(None)
                        ).values(trigger_price=ProtectiveOrder.trigger_price / ca.value))
                    elif ca.kind == "dividend":
                        amt = held_at_ex * ca.value
                        book.cash += amt
                        book.realized_pnl += amt
                        bp.realized_pnl += amt
                    bp.updated_at = book.updated_at = now
                    touched.append({"book": bp.book_id, "qty_after": bp.qty})
                ca.applied_at, ca.applied = now, {"positions": touched}
                n += 1
            await s.commit()
        return n

    # ------------------------------------------------------------------ 3. protective exits
    async def _rearm_lost_exits(self, s: AsyncSession, now: float) -> int:
        """A triggered protective order whose exit order was cancelled/rejected/expired while the position is
        still open gets a fresh exit order. Exit intent survives anything that touches the order row."""
        n = 0
        for po in list((await s.execute(select(ProtectiveOrder).where(
                ProtectiveOrder.status == "triggered", ProtectiveOrder.exit_order_id.is_not(None)))).scalars()):
            ex = await s.get(PaperOrder, po.exit_order_id)
            if ex is not None and ex.status in ("pending", "claimed", "filled"):
                continue
            bp = await s.get(BookPosition, (po.book_id, po.symbol))
            if bp is None or abs(bp.qty) <= DUST:
                po.status = "done"
                continue
            k = int(now)
            order = PaperOrder(idempotency_key=f"protect:{po.id}:r{k}", book_id=po.book_id, symbol=po.symbol,
                               side="sell" if bp.qty > 0 else "buy", purpose=f"exit_{po.kind}", qty=None, reduce_only=True,
                               status="pending", decision_id=po.decision_id, created_by="protective",
                               created_at=now, trigger={"kind": po.kind, "rearmed": True,
                                                        "previous_exit": po.exit_order_id}, conditions={})
            s.add(order)
            await s.flush()
            po.exit_order_id = order.id
            n += 1
        return n

    async def monitor_protective(self) -> int:
        n = 0
        async with self.sf() as s:
            now = self.now()
            n += await self._rearm_lost_exits(s, now)
            active = list((await s.execute(
                select(ProtectiveOrder).where(ProtectiveOrder.status == "active").order_by(ProtectiveOrder.id)
            )).scalars())
            by_pos: dict[tuple[str, str], list[ProtectiveOrder]] = {}
            for po in active:
                by_pos.setdefault((po.book_id, po.symbol), []).append(po)
            for (bid, sym), pos_orders in by_pos.items():
                bp = await s.get(BookPosition, (bid, sym))
                if bp is None or abs(bp.qty) <= DUST:
                    for po in pos_orders:
                        po.status = "cancelled"
                    continue
                short = bp.qty < 0
                pv, _ = await self.price_view(s, sym, now)
                fresh = pv.observed_ts is not None and -60 <= now - pv.observed_ts <= self.limits.max_data_age_seconds
                # the price the exit would trade at: a long sells at the bid, a short buys back at the ask
                px = ((pv.ask if short else pv.bid) or pv.last) if fresh else None
                ref = pv.last_close or bp.avg_price  # last daily close, else the position's cost basis
                if px is not None and market_of(sym) != "crypto" and ref and abs(px / ref - 1) > STOCK_GAP:
                    # A stock gapping >25% vs its last daily close is most often a split/bonus not yet in our
                    # data: do not fire a stop on it; end-of-day data (and the corporate action) settle it.
                    px = None
                fired: ProtectiveOrder | None = None
                for kind in ("stop", "target", "time"):
                    for po in pos_orders:
                        if po.kind != kind or fired:
                            continue
                        if kind == "time" and po.expires_at is not None and now >= po.expires_at:
                            fired = po
                        elif px is not None and po.trigger_price is not None and (
                            (kind == "stop" and (px >= po.trigger_price if short else px <= po.trigger_price))
                            or (kind == "target" and (px <= po.trigger_price if short else px >= po.trigger_price))
                        ):
                            fired = po
                if fired is None:
                    continue
                fired.status, fired.triggered_at = "triggered", now
                fired.observed_price, fired.observed_ts = px, pv.observed_ts if fresh else None
                order = PaperOrder(
                    idempotency_key=f"protect:{fired.id}", book_id=bid, symbol=sym, side="buy" if short else "sell",
                    purpose=f"exit_{fired.kind}", qty=None, reduce_only=True, status="pending",
                    decision_id=fired.decision_id, created_by="protective", created_at=now,
                    trigger={"kind": fired.kind, "trigger_price": fired.trigger_price, "observed_price": px,
                             "observed_ts": fired.observed_ts, "expires_at": fired.expires_at},
                    conditions={},
                )
                s.add(order)
                await s.flush()
                fired.exit_order_id = order.id
                for po in pos_orders:
                    if po is not fired and po.status == "active":
                        po.status = "cancelled"  # one-cancels-other
                n += 1
            await s.commit()
        return n

    # ------------------------------------------------------------------ 4. orders
    async def process_orders(self) -> int:
        n = 0
        now = self.now()
        async with self.sf() as s:
            ids = list((await s.execute(
                select(PaperOrder.id).where(
                    PaperOrder.status == "pending",
                    (PaperOrder.last_checked_at.is_(None)) | (PaperOrder.last_checked_at < now - RECHECK_DEFERRED_S)
                    | (PaperOrder.reduce_only.is_(True)),
                ).order_by(PaperOrder.reduce_only.desc(), PaperOrder.id).limit(100)
            )).scalars())
        for oid in ids:
            if await self.process_one(oid):
                n += 1
        return n

    async def process_one(self, oid: int) -> bool:
        token = uuid.uuid4().hex
        async with self.sf() as s:
            now = self.now()
            bid = (await s.execute(select(PaperOrder.book_id).where(PaperOrder.id == oid))).scalar()
            if bid is not None and s.get_bind().dialect.name == "postgresql":
                # Serialise balance updates per book (READ COMMITTED would otherwise lose a write).
                await s.execute(select(Book).where(Book.id == bid).with_for_update())
            claimed = await s.execute(
                update(PaperOrder)
                .where(PaperOrder.id == oid, PaperOrder.status == "pending")
                .values(status="claimed", claim_token=token, claimed_at=now, attempts=PaperOrder.attempts + 1)
            )
            if claimed.rowcount != 1:  # type: ignore[attr-defined]
                await s.rollback()
                return False
            order = await s.get(PaperOrder, oid)
            assert order is not None
            try:
                if await self.lab.is_pair_entry(s, order):
                    outcome = await self.lab.pair_entry(s, order, token, now)
                else:
                    wait = await self.lab.pair_exit_wait(s, order, now)
                    if wait is not None:
                        order.status, order.status_reason, order.claim_token = "pending", wait, None
                        order.last_checked_at = now
                        outcome = "deferred"
                    else:
                        outcome = await self._evaluate_and_fill(s, order, now)
            except Exception as e:
                await s.rollback()
                self.lab.pairing.clear()
                await report_incident(self.sf, SERVICE, "error", "order_failed", f"order {oid}: {e}")
                return False
            finally:
                self.lab.pairing.clear()
            if outcome == "pair_failed":  # nothing of the pair was committed: refuse both legs in a new transaction
                await s.rollback()
                await self.lab.refuse_pair(oid, now)
                return False
            if outcome == "skip":  # the partner leg is being handled elsewhere
                await s.rollback()
                return False
            await s.commit()
            return outcome == "filled"

    async def _structural_problem(self, s: AsyncSession, order: PaperOrder, book: Book) -> str | None:
        """Reasons an order row must never be acted on, whoever wrote it. The ledger trusts no field."""
        if order.side not in ("buy", "sell"):
            return f"invalid side {order.side!r}"
        if market_of(order.symbol) != book.market:
            return f"{order.symbol} does not belong to the {book.market} market of {book.id}"
        for name in ("notional", "qty"):
            v = getattr(order, name)
            if v is not None and (not math.isfinite(v) or v <= 0):
                return f"{name} must be a positive finite number"
        if not order.reduce_only and (order.side == "buy" or order.purpose == SHORT_ENTRY) and order.notional is None:
            return "a new position needs a notional"
        if order.purpose == SHORT_ENTRY and (order.side != "sell" or order.reduce_only):
            return "a short entry is a sell that opens a position"
        if order.purpose == SHORT_ENTRY and book.mode != "trading":
            return "investing books never sell short"
        lab = is_lab_book(book.id)
        if not lab and (order.purpose.startswith("lab_") or order.created_by == "lab"):
            return "Lab orders trade only in a lab book"
        if order.reduce_only:
            # Reduce-only exits are created by the ledger itself: a triggered stop/target/time order, or a
            # user's pause-and-close request. Anything else claiming to be an exit is refused.
            prot = (await s.execute(select(ProtectiveOrder.id).where(
                ProtectiveOrder.exit_order_id == order.id, ProtectiveOrder.book_id == book.id))).first()
            if prot is None:
                # flatten:<control id>:<book id>:<symbol>; the book id itself contains a colon, so split twice only
                parts = order.idempotency_key.split(":", 2)
                ok = False
                if len(parts) == 3 and parts[0] == "flatten" and parts[1].isdigit():
                    ctl = await s.get(BookControl, int(parts[1]))
                    owners = (book.id, trading_book_of(book.id)) if lab else (book.id,)
                    ok = bool(ctl and ctl.flatten and ctl.book_id in owners
                              and order.idempotency_key == f"flatten:{ctl.id}:{book.id}:{order.symbol}")
                if not ok and lab:
                    return await self.lab.exit_problem(s, order, book, self.now())
                if not ok:
                    return "reduce-only exit not created by the ledger (no protective order or close request)"
            return None
        if lab:
            return await self.lab.entry_problem(s, order, book, self.now())
        cfg = await self.active_config(s, book.id) or {}
        listed = {a.get("symbol") for a in cfg.get("assets", [])} | set(cfg.get("symbols", []))
        if (order.side == "buy" or order.purpose == SHORT_ENTRY) and order.symbol not in listed:
            ok_sat = False
            if order.purpose == "opportunity_buy" and order.decision_id is not None:
                from trading_ai.core.models import Decision

                dec = await s.get(Decision, order.decision_id)
                notes = ((dec.final or {}).get("guards") or {}).get("investing_advice") or [] if dec else []
                accepted = next((n.split(":", 1)[1].split(",") for n in notes
                                 if isinstance(n, str) and n.startswith("accepted_opportunities:")), [])
                ok_sat = dec is not None and dec.book_id == book.id and order.symbol in accepted
            if not ok_sat:
                return f"{order.symbol} is not in {book.id}'s configured assets"
        if order.decision_id is not None:
            from trading_ai.core.models import Decision

            dec = await s.get(Decision, order.decision_id)
            if dec is not None and is_archived(dec.book_id):
                return "decided before the portfolio was reset"
            if dec is None or dec.book_id != book.id:
                return "order references a decision of another book"
        return None

    async def _order_views(self, s: AsyncSession, order: PaperOrder, book: Book, now: float) -> _Views:
        """What the engine sees for this order: eligibility, price, the book's state and the order itself."""
        mode, market = book.mode, book.market
        first_seen = float((order.risk or {}).get("first_seen_at") or now)
        inst = await s.get(Instrument, order.symbol)
        liq = dict(inst.liquidity or {}) if inst else None
        eligible = self.limits.is_eligible(order.symbol, market, liq)
        if inst is None and not eligible[0] and order.symbol not in self.limits.allowed_symbols:
            # No instrument/liquidity data yet is not evidence of ineligibility: wait, don't reject.
            eligible = (False, "UNKNOWN: no instrument data yet")
        suspect = (await s.execute(select(CorporateAction.ex_date).where(
            CorporateAction.symbol == order.symbol, CorporateAction.kind == "suspect",
            CorporateAction.applied_at.is_(None)).limit(1))).scalar()
        if suspect:
            eligible = (False, f"unexplained price gap on {suspect}: review before buying")
        pv, raw_book = await self.price_view(s, order.symbol, now)
        bp = await s.get(BookPosition, (book.id, order.symbol))
        st = await self.book_state(s, book, now)
        pos_value = abs(next((p["value"] for p in st["positions"] if p["symbol"] == order.symbol), 0.0))
        hour_ago, day_start = now - 3600, now - (now % 86400)
        counts = (await s.execute(select(
            func.count(PaperFill.id).filter(PaperFill.ts >= hour_ago),
            func.count(PaperFill.id).filter(PaperFill.ts >= day_start),
        ).where(PaperFill.book_id == book.id))).one()
        cfg = await self.active_config(s, book.id)
        bv = BookView(
            status=book.status, halted=bool(book.halted_reason), cash=st["buying_power"], equity=st["equity"],
            position_qty=bp.qty if bp else 0.0, position_value=pos_value,
            gross_exposure=st["gross"], short_exposure=st["short_value"], open_positions=len(st["positions"]),
            day_start_equity=book.day_start_equity, day_start_contributed=book.day_start_contributed,
            net_contributed=book.net_contributed, orders_last_hour=int(counts[0]), orders_today=int(counts[1]),
            # Manual kill switch and the supervisor's automatic pause (stale data, error spikes) both
            # block new exposure; exits are never blocked.
            kill_switch=await flag_active(s, KILL_SWITCH) or await flag_active(s, TRADING_PAUSED),
        )
        ov = OrderView(
            book_mode=mode, market=market, symbol=order.symbol, side=order.side,  # type: ignore[arg-type]
            purpose=order.purpose, notional=order.notional, qty=order.qty, reduce_only=order.reduce_only,
            created_at=order.created_at, first_close_session=first_close_session(market, first_seen),
            expires_at=order.expires_at, conditions=dict(order.conditions or {}),
            lot_size=(inst.lot_size if inst else (1.0 if market == "in" else 0.0)),
        )
        return _Views(first_seen, eligible, pv, raw_book, bp, st, cfg, bv, ov)

    def _decide(self, book: Book, v: _Views, now: float) -> OrderDecision:
        return evaluate_order(v.ov, v.bv, v.pv, self.limits, _user_limits(v.cfg), v.eligible, now,
                              short_allowed=self.short_allowed(book.mode, book.market, v.cfg, book.id),
                              short_limits=self.short_limits_for(book.id, book.market))

    async def _evaluate_and_fill(self, s: AsyncSession, order: PaperOrder, now: float) -> str:
        if is_live_book_id(order.book_id):
            order.status, order.status_reason, order.processed_at = "rejected", LIVE_REFUSED, now
            return "rejected"
        if is_lab_book(order.book_id) and await s.get(Book, order.book_id) is None:
            order.status, order.status_reason, order.processed_at = "rejected", "the lab book is not funded", now
            return "rejected"
        if await s.get(Book, order.book_id) is None:  # an order never creates a book (a removed one stays removed)
            order.status, order.status_reason, order.processed_at = "rejected", "no such portfolio", now
            return "rejected"
        book = await self.ensure_book(s, order.book_id, now)
        mode, market = book.mode, book.market
        bad = await self._structural_problem(s, order, book)
        lab_resized: dict[str, float] = {}
        if bad is None and is_lab_book(book.id) and order.purpose == "lab_entry":
            room = await self.lab.entry_room(s, order, book, now)
            if isinstance(room, str):
                bad = room
            elif room < max(self.limits.min_order(market), 1e-9):
                bad = f"the finding already holds its share (room {max(room, 0.0):,.2f})"
            elif order.notional is not None and order.notional > room:
                lab_resized = {"asked": order.notional, "room": room}
                order.notional = room
        if bad:
            order.status, order.status_reason, order.processed_at = "rejected", bad, now
            order.risk = {"verdict": "reject", "reasons": [bad], "structural": True}
            return "rejected"
        fund_brake: dict[str, float] = {}
        if mode == "trading" and not order.reduce_only:
            # The fund's drawdown brake (risk/fund_ledger.py) shrinks new entries; exits are never touched.
            # Sized from what the order first asked for, so a deferred order is not shrunk again on each pass.
            mult = await risk_mult(s, market)
            prev = (order.risk or {}).get("fund_brake") or {}
            if mult < 1.0 or prev:
                asked_n = prev.get("asked_notional", order.notional)
                asked_q = prev.get("asked_qty", order.qty)
                order.notional = asked_n * mult if asked_n is not None else None
                order.qty = asked_q * mult if asked_q is not None else None
                fund_brake = {"mult": mult}
                if asked_n is not None:
                    fund_brake["asked_notional"] = asked_n
                if asked_q is not None:
                    fund_brake["asked_qty"] = asked_q
        v = await self._order_views(s, order, book, now)
        first_seen, pv, raw_book, bp, st, ov = v.first_seen, v.pv, v.raw_book, v.bp, v.st, v.ov
        dec = self._decide(book, v, now)
        risk = dec.as_dict() | {"limits_hash": self.limits_hash[:16], "price_source": pv.source,
                                "price_ts": pv.observed_ts, "evaluated_at": now, "first_seen_at": first_seen}
        if lab_resized:
            risk["lab_resized"] = lab_resized
        if fund_brake:
            risk["fund_brake"] = fund_brake
        order.risk = risk
        order.last_checked_at = now
        if dec.verdict == "defer":
            order.status, order.status_reason = "pending", "; ".join(dec.reasons)
            order.claim_token = None
            return "deferred"
        if dec.verdict in ("reject", "expire"):
            order.status = "rejected" if dec.verdict == "reject" else "expired"
            order.status_reason, order.processed_at = "; ".join(dec.reasons), now
            return order.status

        fill, price_source = self._simulate(order, market, dec.qty, pv, raw_book)
        if fill is None:
            order.status, order.status_reason = "pending", "no fillable liquidity in the observed book"
            return "deferred"
        effect = effect_of(fill.side, bp.qty if bp else 0.0)
        if effect == "open" and order.reduce_only:
            # an exit may only reduce: the position it was meant to close is gone
            order.status, order.status_reason, order.processed_at = "rejected", "nothing left to close", now
            return "rejected"
        if effect == "open" and fill.side == "buy" and fill.notional + fill.fee > st["buying_power"]:
            fill = self._shrink_to_cash(fill, st["buying_power"], ov.lot_size)
            if fill is None:
                order.status, order.status_reason, order.processed_at = "rejected", "insufficient cash", now
                return "rejected"
        if effect == "open" and fill.side == "sell":
            open_fee = fill.notional * self.short_limits_for(book.id, market).open_fee_bps / 1e4
            if open_fee > 0:
                fill = replace(fill, fee=fill.fee + open_fee,
                               fee_detail=dict(fill.fee_detail or {}, short_open_fee=open_fee))
        pos = PositionState(bp.qty, bp.avg_price, bp.realized_pnl) if bp else PositionState()
        new_cash, new_pos, realized, _ = apply_signed_fill(book.cash, pos, fill)
        if bp is None:
            bp = BookPosition(book_id=book.id, symbol=order.symbol, qty=0.0, avg_price=0.0, realized_pnl=0.0,
                              opened_at=now, updated_at=now, entry_decision_id=order.decision_id)
            s.add(bp)
        if abs(bp.qty) <= DUST and abs(new_pos.qty) > DUST:
            bp.opened_at, bp.entry_decision_id = now, order.decision_id
        bp.qty, bp.avg_price, bp.realized_pnl, bp.updated_at = new_pos.qty, new_pos.avg_price, new_pos.realized_pnl, now
        book.cash = new_cash
        book.realized_pnl += realized
        book.fees_paid += fill.fee
        book.updated_at = now
        row = PaperFill(
            order_id=order.id, book_id=book.id, symbol=order.symbol, side=fill.side, qty=fill.qty,
            price=fill.avg_price, notional=fill.notional, fee=fill.fee, fee_detail=fill.fee_detail,
            slippage_bps=fill.slippage_bps, realized_pnl=realized, price_source=price_source,
            quote_ts=pv.observed_ts or now, reference_mid=pv.mid, decision_id=order.decision_id, ts=now,
            effect=effect,
        )
        s.add(row)
        await s.flush()  # UNIQUE(order_id) is enforced here
        self._fault("after_fill_flush")
        order.status, order.processed_at = "filled", now
        order.status_reason = "; ".join(dec.reasons)
        if effect == "open" and (mode == "trading" or (order.conditions or {}).get("satellite")) and not (
                is_lab_book(book.id) and order.id in self.lab.pairing):  # a per-leg stop would break the hedge
            self._add_protection(s, order, row, now)
        if is_lab_book(book.id):
            await self.lab.on_fill(s, order, row.id, new_pos.qty, now)
        if effect == "close" and abs(new_pos.qty) <= DUST:
            await s.execute(update(ProtectiveOrder).where(
                ProtectiveOrder.book_id == book.id, ProtectiveOrder.symbol == order.symbol,
                ProtectiveOrder.status.in_(("active", "triggered"))).values(status="done"))
        if book.cash < -1e-9 and not book.halted_reason:
            # Buying back a short is never refused, so a short that ran far against the book can leave cash
            # below zero. New exposure stops until someone looks at it.
            book.halted_reason = f"cash {book.cash:,.2f} below zero after buying back a short: reduce-only"
        return "filled"

    def short_limits_for(self, book_id: str, market: str) -> ShortLimits:
        """A lab book shorts only under the market's `lab_short` limits (Lab pair findings); every other book under
        `short`."""
        m = self.limits.market(market)
        return m.lab_short if is_lab_book(book_id) else m.short

    def short_allowed(self, mode: str, market: str, cfg: dict[str, Any] | None,
                      book_id: str = "") -> tuple[bool, str]:
        """May this book open shorts: the market's hard limit AND the book's own setting."""
        if mode != "trading":
            return False, "investing books never sell short"
        if is_lab_book(book_id):
            if not self.limits.market(market).lab_short.enabled:
                return False, f"paper shorts for Lab pairs are not switched on for {market} (market_limits.yaml)"
            return True, "paper shorts for a Lab pair allowed"
        if not self.limits.market(market).short.enabled:
            return False, f"short selling is not switched on for the {market} market (market_limits.yaml)"
        if (cfg or {}).get("short_selling", "auto") == "off":
            return False, "short selling is switched off in this book's settings"
        return True, "short selling allowed"

    def _simulate(
        self, order: PaperOrder, market: str, qty: float, pv: PriceView, raw_book: Any
    ) -> tuple[SimFill | None, str]:
        """Price a fill from what was actually observed. Returns (fill, price source label)."""
        side: Any = order.side
        if market == "crypto":
            bids, asks = raw_book if raw_book else ([], [])
            f = self.executor.simulate_market_order(side, qty, bids, asks)
            if f is None:
                return None, "kraken_book"
            fee, detail = fees_for("crypto", side, f.qty, f.notional, self.fees, self.cfg.execution.taker_fee_bps)
            return replace(f, fee=fee, fee_detail=detail), "kraken_book"
        if market == "us":
            u = self.fees.us
            price, mid, src = price_from_quote(side, pv.bid, pv.ask, pv.last or 0.0, u.slippage_bps,
                                               u.assumed_half_spread_bps)
            notional = qty * price
            fee, detail = fees_for("us", side, qty, notional, self.fees)
            slip = (price / mid - 1) * 1e4 * (1 if side == "buy" else -1) if mid else 0.0
            return SimFill(side, qty, price, notional, fee, slip, False, detail), src
        price = price_from_close(side, pv.last or 0.0, self.fees.in_.slippage_bps)
        notional = qty * price
        fee, detail = fees_for("in", side, qty, notional, self.fees)
        return (SimFill(side, qty, price, notional, fee, self.fees.in_.slippage_bps, False, detail),
                f"nse_official_close:{pv.session_date}")

    @staticmethod
    def _shrink_to_cash(fill: SimFill, cash: float, lot: float) -> SimFill | None:
        if cash <= 0:
            return None
        f = cash * 0.999 / (fill.notional + fill.fee)
        qty = fill.qty * f
        if lot > 0:
            qty = math.floor(qty / lot) * lot
        if qty <= 0:
            return None
        k = qty / fill.qty
        detail = {key: v * k for key, v in (fill.fee_detail or {}).items() if isinstance(v, (int, float))}
        return replace(fill, qty=qty, notional=fill.notional * k, fee=fill.fee * k, fee_detail=detail)

    def _add_protection(self, s: AsyncSession, order: PaperOrder, fill: PaperFill, now: float) -> None:
        c = order.conditions or {}
        if order.book_id.startswith("investing:"):
            # investing books hold through volatility; only satellite opportunities carry exits
            if c.get("satellite"):
                s.add(ProtectiveOrder(book_id=order.book_id, symbol=order.symbol, kind="stop",
                                      trigger_price=fill.price * (1 - float(c.get("stop_pct", 0.15))),
                                      entry_fill_id=fill.id, decision_id=order.decision_id, status="active",
                                      created_at=now))
                s.add(ProtectiveOrder(book_id=order.book_id, symbol=order.symbol, kind="time",
                                      expires_at=now + float(c.get("max_hold_hours", 4320)) * 3600,
                                      entry_fill_id=fill.id, decision_id=order.decision_id, status="active",
                                      created_at=now))
            return
        if order.purpose == SHORT_ENTRY:  # the stop is above a short: the tighter of the plan's and the hard limit's
            hard_stop = fill.price * (1 + self.limits.stop_loss_pct)
            stop = min(float(c["stop_price"]), hard_stop) if c.get("stop_price") else hard_stop
        else:
            hard_stop = fill.price * (1 - self.limits.stop_loss_pct)
            stop = max(float(c["stop_price"]), hard_stop) if c.get("stop_price") else hard_stop
        s.add(ProtectiveOrder(book_id=order.book_id, symbol=order.symbol, kind="stop",
                              trigger_price=stop, entry_fill_id=fill.id,
                              decision_id=order.decision_id, status="active", created_at=now))
        if c.get("target_price"):
            s.add(ProtectiveOrder(book_id=order.book_id, symbol=order.symbol, kind="target",
                                  trigger_price=float(c["target_price"]), entry_fill_id=fill.id,
                                  decision_id=order.decision_id, status="active", created_at=now))
        if c.get("max_hold_hours"):
            s.add(ProtectiveOrder(book_id=order.book_id, symbol=order.symbol, kind="time",
                                  expires_at=now + float(c["max_hold_hours"]) * 3600, entry_fill_id=fill.id,
                                  decision_id=order.decision_id, status="active", created_at=now))

    # ------------------------------------------------------------------ 5. marks & snapshots
    async def mark_books(self, force_snapshot: bool = False) -> None:
        halted: list[str] = []
        async with self.sf() as s:
            now = self.now()
            snap_due = force_snapshot or now - self._last_snapshot >= self.cfg.schedule.snapshot_seconds
            for book in list((await s.execute(select(Book))).scalars()):
                st = await self.book_state(s, book, now)
                eq = st["equity"]
                if eq > book.peak_equity:
                    book.peak_equity = eq
                today = utc_day(now)
                if book.day_start_equity <= 0 < eq:
                    # A book funded today gets its baseline now, so the daily-loss limit works on day one.
                    book.day_start_equity, book.day_start_contributed = eq, book.net_contributed
                if book.day != today:
                    book.day, book.day_start_equity, book.day_start_contributed = today, eq, book.net_contributed
                # a lab book is not halted on drawdown: its findings are demoted instead (research/cycle.py)
                if (book.mode == "trading" and not is_lab_book(book.id) and book.peak_equity > 0
                        and not book.halted_reason):
                    dd = 1 - eq / book.peak_equity
                    if dd >= self.limits.max_drawdown_pct:
                        book.halted_reason = f"drawdown {dd:.2%} >= {self.limits.max_drawdown_pct:.0%}: reduce-only"
                        halted.append(f"{book.id}: {book.halted_reason}")
                if snap_due:
                    stops = {po.symbol: po.trigger_price for po in (await s.execute(select(ProtectiveOrder).where(
                        ProtectiveOrder.book_id == book.id, ProtectiveOrder.status == "active",
                        ProtectiveOrder.kind == "stop"))).scalars()}
                    risk = sum(max(0.0, p["qty"] * (p["mark"] - (stops.get(p["symbol"]) or p["mark"])))
                               for p in st["positions"])
                    s.add(BookSnapshot(
                        ts=now, book_id=book.id, equity=eq, cash=book.cash, positions_value=st["positions_value"],
                        net_contributed=book.net_contributed, realized_pnl=book.realized_pnl,
                        unrealized_pnl=sum(p["unrealized"] for p in st["positions"]), open_risk=risk,
                        stale_marks=st["stale"],
                    ))
            if snap_due:
                self._last_snapshot = now
            await s.commit()
        for msg in halted:
            await report_incident(self.sf, SERVICE, "critical", "book_halted", msg)
        await self._prune_snapshots()

    async def _prune_snapshots(self) -> None:
        """Finding 10: keep one snapshot per minute for 2 days, then one per hour (bounded growth)."""
        now = self.now()
        if now - getattr(self, "_last_prune", 0.0) < 3600:
            return
        self._last_prune = now
        from sqlalchemy import delete
        from sqlalchemy import func as sfunc

        async with self.sf() as s:
            keep = select(sfunc.min(BookSnapshot.id)).where(BookSnapshot.ts < now - 2 * 86400).group_by(
                BookSnapshot.book_id, sfunc.floor(BookSnapshot.ts / 3600))
            await s.execute(delete(BookSnapshot).where(BookSnapshot.ts < now - 2 * 86400,
                                                       BookSnapshot.id.not_in(keep)))
            await s.commit()

    async def accrue_borrow(self) -> int:
        """Charge each short the cost of borrowing it, from the last charged period to the latest whole hour.
        Exactly once: a period is a row with UNIQUE(book_id, symbol, period_end), written in the same
        transaction as the cash change; a crash before commit charges nothing, a rerun finds the row."""
        n = 0
        now = self.now()
        end = math.floor(now / BORROW_PERIOD_S) * BORROW_PERIOD_S
        async with self.sf() as s:
            shorts = list((await s.execute(select(BookPosition).where(BookPosition.qty < 0))).scalars())
        for ref in shorts:
            async with self.sf() as s:
                bp = await s.get(BookPosition, (ref.book_id, ref.symbol))
                book = await s.get(Book, ref.book_id)
                if bp is None or book is None or bp.qty >= 0:
                    continue
                opened = float(bp.opened_at or bp.updated_at or now)
                last = (await s.execute(select(func.max(BorrowCharge.period_end)).where(
                    BorrowCharge.book_id == bp.book_id, BorrowCharge.symbol == bp.symbol,
                    BorrowCharge.period_end > opened))).scalar()
                start = float(last) if last else opened
                if end - start < BORROW_PERIOD_S - 1e-6:
                    continue
                rate = self.short_limits_for(book.id, book.market).borrow_bps_per_year
                mk, _, _ = await self.mark(s, bp.symbol, now, bp.avg_price)
                amount = -bp.qty * mk * rate / 1e4 * (end - start) / (365.0 * 86400.0)
                owner = await s.get(LabPosition, (bp.book_id, bp.symbol)) if is_lab_book(bp.book_id) else None
                s.add(BorrowCharge(book_id=bp.book_id, symbol=bp.symbol, period_start=start, period_end=end,
                                   qty=-bp.qty, mark=mk, rate_bps_year=rate, amount=amount, ts=now,
                                   finding_id=owner.finding_id if owner is not None else None))
                book.cash -= amount
                book.realized_pnl -= amount
                book.fees_paid += amount
                bp.realized_pnl -= amount
                bp.updated_at = book.updated_at = now
                try:
                    await s.commit()
                except Exception:  # a racing worker charged this period first
                    await s.rollback()
                    continue
                n += 1
        return n

    async def schedule_contributions(self) -> int:
        """Scheduled paper contributions (new capital, never profit). Idempotent per schedule period."""
        from trading_ai.modes.config import InvestingConfig
        from trading_ai.modes.requests import request_movement
        from trading_ai.modes.schedule import due, period_key

        n = 0
        now = self.now()
        async with self.sf() as s:
            for book in list((await s.execute(select(Book).where(Book.status == "active",
                                                                 Book.mode == "investing"))).scalars()):
                raw = await self.active_config(s, book.id)
                if not raw:
                    continue
                cfg = InvestingConfig.model_validate(raw)
                c = cfg.contribution
                if c.amount <= 0 or c.schedule.cadence == "none":
                    continue
                last = (await s.execute(select(func.max(CashMovement.requested_at)).where(
                    CashMovement.book_id == book.id, CashMovement.kind == "contribution",
                    CashMovement.requested_by == "scheduler"))).scalar()
                tz = CATALOG[book.market].tz
                if due(c.schedule, max(book.created_at, last or 0.0), now, tz):
                    pk = period_key(c.schedule, now, tz)
                    if await request_movement(s, f"contrib:{book.id}:{pk}", book.id, "contribution", c.amount,
                                              "scheduler", f"scheduled contribution ({c.schedule.cadence})"):
                        n += 1
            await s.commit()
        return n

    async def _fund_step(self) -> int:
        """The fund layer (risk/fund_ledger.py) must never stop the ledger: it is reported and the step runs on."""
        try:
            return await self.fund.step()
        except Exception as e:
            log.exception("fund step failed")
            await report_incident(self.sf, SERVICE, "error", "fund_step_error", f"{type(e).__name__}: {e}"[:500])
            return 0

    async def _lab_step(self, name: str) -> int:
        """A Lab problem must never stop the ledger: it is reported and the rest of the step runs."""
        try:
            return await (self.lab.funding() if name == "funding" else self.lab.backstop())
        except Exception as e:
            log.exception("lab %s failed", name)
            await report_incident(self.sf, SERVICE, "error", f"lab_{name}_error", f"{type(e).__name__}: {e}"[:500])
            return 0

    async def step(self) -> dict[str, int]:
        out = {
            "contributions": await self.schedule_contributions(),
            "controls": await self.apply_controls(),
            "lab_funding": await self._lab_step("funding"),
            "fund": await self._fund_step(),
            "movements": await self.apply_cash_movements(),
            "corporate_actions": await self.apply_corporate_actions(),
            "protective": await self.monitor_protective(),
            "lab_closes": await self._lab_step("backstop"),
            "fills": await self.process_orders(),
            "borrow": await self.accrue_borrow(),
        }
        await self.mark_books()
        return out

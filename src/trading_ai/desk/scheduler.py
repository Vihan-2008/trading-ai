"""Event producers and the desk worker. Code decides *whether* the desk is needed.

Trading: on each newly closed candle of the book's timeframe, the deterministic screen (setups,
capacity, circuit breaker, data freshness) runs. Only a real candidate creates a decision + job.
Investing: contributions and purchases follow the user's calendar; a rebalance check runs once a
day in code and records a "hold" explanation when nothing is due (no model call).
A quiet tick therefore creates no decision, no job, and makes zero model calls.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select

from trading_ai.agents.data import load_candles
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory, insert_ignore
from trading_ai.core.models import (
    Book,
    BookPosition,
    Decision,
    Heartbeat,
    ModeConfig,
    PaperFill,
    PaperOrder,
    ScanTally,
)
from trading_ai.core.ops import beat, report_incident
from trading_ai.core.timeutil import now_ts
from trading_ai.desk import jobs
from trading_ai.desk.grokbot import AwaitingReview, connection_state
from trading_ai.desk.runner import Desk, _mark
from trading_ai.markets.catalog import CATALOG, session_date
from trading_ai.markets.fees import FeeSchedules
from trading_ai.modes.config import (
    TIMEFRAME_MIN,
    InvestingConfig,
    TradingConfig,
    min_trade_for,
    order_bounds,
    parse_config,
    short_limits,
    user_max_order,
)
from trading_ai.modes.investing import rebalance_check
from trading_ai.modes.schedule import due, period_key
from trading_ai.pipeline.scout_chart import chart, scout

log = logging.getLogger(__name__)
SERVICE = "orchestrator"
# A scheduled purchase that ended with no fill at all (its orders expired, or the desk deferred it)
# is tried again a day later instead of waiting a whole period, at most this many times. Orders the
# risk engine refused are not retried: the same order would be refused again.
PURCHASE_RETRY_AFTER_S = 20 * 3600
MAX_PURCHASE_RETRIES = 3


def per_side_cost_rate(market: str, fees: FeeSchedules, taker_bps: float) -> float:
    """Expected cost of ONE side (fee + slippage) as a fraction of notional. Round trip = 2x."""
    if market == "crypto":
        return (taker_bps + fees.crypto.extra_slippage_bps) / 1e4
    if market == "us":
        return (fees.us.slippage_bps + fees.us.sec_fee_per_million_sell / 1e4 / 2) / 1e4
    f = fees.in_
    return f.stt_pct + f.stamp_duty_buy_pct / 2 + f.exchange_txn_pct * (1 + f.gst_pct) + f.slippage_bps / 1e4


@dataclass
class Scheduler:
    cfg: AppConfig
    sf: SessionFactory
    desk: Desk
    hard: dict[str, Any]  # {"trading_max_order": float, "investing_max_order": {"USD":..,"INR":..}}
    fees: FeeSchedules
    clock: Any = now_ts
    worker: str = field(default_factory=lambda: f"desk-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    stats: dict[str, Any] = field(default_factory=dict)
    _tallied: set[tuple[Any, ...]] = field(default_factory=set)

    async def _tally(self, book_id: str, outcome: str, key: tuple[Any, ...]) -> None:
        """Count one outcome once per key (a bar, or a bar period for book-level blocks). Never raises."""
        if (book_id, outcome, *key) in self._tallied:
            return
        if len(self._tallied) > 50_000:
            self._tallied.clear()
        self._tallied.add((book_id, outcome, *key))
        now = self.clock()
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        try:
            async with self.sf() as s:
                row = await s.get(ScanTally, (book_id, day))
                if row is None:
                    s.add(ScanTally(book_id=book_id, day=day, counts={outcome: 1}, first_ts=now, updated_at=now))
                else:
                    row.counts = {**(row.counts or {}), outcome: int((row.counts or {}).get(outcome, 0)) + 1}
                    row.updated_at = now
                await s.commit()
        except Exception:  # a statistic must never stop trading decisions
            log.warning("scan tally write failed", exc_info=True)

    async def _create(self, key: str, book_id: str, symbol: str | None, kind: str, trigger: dict[str, Any]) -> bool:
        now = self.clock()
        from trading_ai.core.models import Job

        async with self.sf() as s:  # the decision and its job commit together: no orphaned decisions
            created = await insert_ignore(s, Decision, {
                "event_key": key, "book_id": book_id, "symbol": symbol, "kind": kind, "trigger": trigger,
                "status": "queued", "created_at": now, "cost_usd": 0.0}, ["event_key"])
            did = (await s.execute(select(Decision.id).where(Decision.event_key == key))).scalar()
            if created:
                await insert_ignore(s, Job, {"kind": "decision", "key": key, "payload": {"decision_id": did},
                                             "status": "queued", "attempts": 0, "max_attempts": 5,
                                             "run_after": now_ts(), "created_at": now_ts(),
                                             "updated_at": now_ts()}, ["key"])
            await s.commit()
        return created

    async def _books(self) -> list[tuple[Book, Any]]:
        out = []
        async with self.sf() as s:
            for b in (await s.execute(select(Book).where(Book.status == "active"))).scalars():
                row = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == b.id)
                                       .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
                if row is not None:
                    out.append((b, parse_config(row.config)))
        return out

    # ------------------------------------------------------------------ trading
    async def _consecutive_losses(self, book_id: str) -> tuple[int, float | None]:
        async with self.sf() as s:
            closing = (PaperFill.effect == "close") | (PaperFill.effect.is_(None) & (PaperFill.side == "sell"))
            rows = list((await s.execute(select(PaperFill).where(PaperFill.book_id == book_id, closing)
                                         .order_by(PaperFill.id.desc()).limit(50))).scalars())
        n = 0
        for r in rows:
            if r.realized_pnl < 0:
                n += 1
            else:
                break
        return n, (rows[0].ts if rows else None)

    async def scan_trading(self, book: Book, tc: TradingConfig) -> dict[str, Any]:
        now = self.clock()
        interval = TIMEFRAME_MIN[tc.timeframe]
        res: dict[str, Any] = {"candidates": 0, "stale": [], "screened": 0, "blocked": None}
        period = (int(now // (interval * 60)),)
        if book.halted_reason:
            res["blocked"] = book.halted_reason
            await self._tally(book.id, "blocked_halted", period)
            return res
        losses, last_loss = await self._consecutive_losses(book.id)
        if losses >= self.cfg.desk.max_consecutive_losses and last_loss and \
                now - last_loss < self.cfg.desk.loss_cooldown_hours * 3600:
            res["blocked"] = f"circuit breaker: {losses} consecutive losing trades; cooling down"
            await self._tally(book.id, "blocked_breaker", period)
            return res
        async with self.sf() as s:
            held = {p.symbol for p in (await s.execute(select(BookPosition).where(
                BookPosition.book_id == book.id, BookPosition.qty != 0))).scalars()}  # long or short
        if len(held) >= tc.max_open_positions:
            res["blocked"] = "max open positions reached"
            await self._tally(book.id, "blocked_max_positions", period)
            return res
        if not tc.symbols:
            res["blocked"] = "no symbols to trade yet: " + await self._data_note(book.market)
            await self._tally(book.id, "blocked_no_symbols", period)
            return res
        fee = per_side_cost_rate(book.market, self.fees, self.cfg.execution.taker_fee_bps)
        equity = book.cash + sum((await self._values(book.id)).values())
        _, max_hard = order_bounds(self.hard, "trading", book.market, equity)
        short_lim = short_limits(self.hard, book.market)
        allow_short = bool(short_lim) and tc.short_selling != "off"
        for sym in tc.symbols:
            if sym in held:
                continue
            async with self.sf() as s:
                open_dec = (await s.execute(select(Decision.id).where(
                    Decision.book_id == book.id, Decision.symbol == sym,
                    Decision.status.in_(("queued", "running"))).limit(1))).first()
            if open_dec:
                continue  # one open decision per symbol: no double entry while a review is pending
            async with self.sf() as s:
                c = await load_candles(s, sym, interval, 200)
            if len(c) < 60:
                res["stale"].append(f"{sym}: not enough candles")
                await self._tally(book.id, "stale", (sym, *period))
                continue
            last_close_time = float(c.ts[-1]) + interval * 60
            if now - last_close_time > 2 * interval * 60 + 120:
                res["stale"].append(f"{sym}: last closed candle {int((now - last_close_time) / 60)} min old")
                await self._tally(book.id, "stale", (sym, *period))
                continue
            res["screened"] += 1
            bar = (sym, int(c.ts[-1]))
            await self._tally(book.id, "screened", bar)
            key = f"trade:{book.id}:{sym}:{interval}:{int(c.ts[-1])}"
            setup = chart(sym, c, allow_short=allow_short)
            if isinstance(setup, str):
                await self._tally(book.id, "no_setup", bar)
                continue
            if setup.name not in tc.setups:
                await self._tally(book.id, "setup_off", bar)
                continue
            await self._tally(book.id, "setup", bar)
            sigs = scout(sym, c)
            sig_list = [x.detail for x in sigs] if isinstance(sigs, list) else []
            conflicts = setup.name == "range_mean_reversion" and bool(sig_list)  # falling knife / squeeze?
            trig = {"setup": setup.name, "detail": setup.detail, "signals": sig_list, "conflicts": conflicts,
                    "candle_ts": float(c.ts[-1]), "interval_min": interval, "fee_rate": fee,
                    "max_order_hard": max_hard, "direction": setup.direction}
            if setup.direction == "short":
                trig["short_limits"] = short_lim
            if await self._create(key, book.id, sym, "trade_entry", trig):
                res["candidates"] += 1
        return res

    # ------------------------------------------------------------------ investing
    async def _last(self, book_id: str, kind: str) -> float | None:
        async with self.sf() as s:
            return (await s.execute(select(func.max(Decision.created_at)).where(
                Decision.book_id == book_id, Decision.kind == kind))).scalar()

    async def scan_investing(self, book: Book, ic: InvestingConfig) -> dict[str, Any]:
        now = self.clock()
        tz = CATALOG[book.market].tz
        res: dict[str, Any] = {"queued": []}
        if not ic.assets:
            # Automatic allocation not picked yet (the risk process does it once market data exists).
            res["waiting"] = "waiting for the automatic asset selection: " + await self._data_note(book.market)
            return res
        cur = book.currency
        equity = book.cash + sum((await self._values(book.id)).values())
        venue_min, max_hard = order_bounds(self.hard, "investing", book.market, equity)
        fee = per_side_cost_rate(book.market, self.fees, self.cfg.execution.taker_fee_bps)
        mt = min_trade_for(ic, equity, venue_min)
        trig_base = {"max_order_hard": max_hard, "fee_rate": fee, "min_trade": mt, "currency": cur}
        # contributions: new paper capital, never profit
        c = ic.contribution
        _ = c  # scheduled contributions are created by the ledger service (risk/ledger_service.py)
        # scheduled purchase (or a retry of one that bought nothing)
        last_buy = await self._last(book.id, "scheduled_purchase")
        initial = last_buy is None and ic.start_immediately and book.cash > 0
        pk: str | None = None
        if initial:
            pk, occasion = "initial", "initial"
        elif ic.purchase.cadence != "none" and due(ic.purchase, last_buy or book.created_at, now, tz):
            pk, occasion = period_key(ic.purchase, now, tz), "scheduled"
        else:
            pk, occasion = await self._purchase_retry(book.id, now), "retry"
        if pk is not None:
            busy_now = await self._busy(book.id)
            async with self.sf() as s:
                missing = [a.symbol for a in ic.assets if await _mark(s, a.symbol) is None]
            if busy_now:
                # Earlier orders are still waiting for a fill: buying again now would spend the same
                # cash twice. The purchase stays due and is created once they settle.
                res["waiting"] = f"purchase {pk} waits for this book's open orders to fill first"
            elif missing:
                # Prices not observed yet (feed starting or down): wait inside the period instead of
                # creating orders that cannot be priced. Shown on the dashboard as a scan note.
                res["waiting"] = f"purchase {pk} waiting for prices: {', '.join(missing[:5])}"
            elif await self._create(f"invest:{book.id}:purchase:{pk}", book.id, None, "scheduled_purchase",
                                  trig_base | {"period": pk, "occasion": occasion,
                                               "cadence": ic.purchase.cadence}):
                res["queued"].append(f"purchase {pk}")
        # daily rebalance evaluation (code); the desk only runs if something is due
        today = session_date(book.market, now)
        key = f"invest:{book.id}:rebalance:{today}"
        async with self.sf() as s:
            exists = (await s.execute(select(Decision.id).where(Decision.event_key == key))).first()
        busy = await self._busy(book.id)
        values = await self._values(book.id) if not exists and not busy else {}
        if not exists and not busy and not values:
            async with self.sf() as s:
                await insert_ignore(s, Decision, {
                    "event_key": key, "book_id": book.id, "symbol": None, "kind": "rebalance",
                    "trigger": trig_base, "status": "decided", "action": "hold", "plan": None,
                    "final": {"rationale": "nothing invested yet: scheduled purchases build the allocation; "
                                           "rebalancing starts once there are holdings"},
                    "created_at": now, "decided_at": now, "cost_usd": 0.0}, ["event_key"])
                await s.commit()
        elif not exists and not busy:
            last_rb = await self._last(book.id, "rebalance")
            cal_days = 30 if ic.rebalance.calendar == "monthly" else 91
            cal_due = (now - (last_rb or book.created_at)) >= cal_days * 86400
            plan = rebalance_check(ic, book.cash, values, cal_due, min(user_max_order(ic), max_hard), mt)
            if plan.kind == "hold":
                async with self.sf() as s:
                    await insert_ignore(s, Decision, {
                        "event_key": key, "book_id": book.id, "symbol": None, "kind": "rebalance",
                        "trigger": trig_base | {"calendar_due": cal_due}, "status": "decided", "action": "hold",
                        "plan": plan.as_dict(), "final": {"rationale": " ; ".join(plan.explanation)},
                        "created_at": now, "decided_at": now, "cost_usd": 0.0}, ["event_key"])
                    await s.commit()
            elif await self._create(key, book.id, None, "rebalance", trig_base | {"calendar_due": cal_due}):
                res["queued"].append("rebalance")
        return res

    async def _busy(self, book_id: str) -> bool:
        """Orders still waiting for a fill, or a decision still being made, for this book."""
        async with self.sf() as s:
            if (await s.execute(select(PaperOrder.id).where(
                    PaperOrder.book_id == book_id, PaperOrder.status.in_(("pending", "claimed"))).limit(1))).first():
                return True
            return bool((await s.execute(select(Decision.id).where(
                Decision.book_id == book_id, Decision.status.in_(("queued", "running"))).limit(1))).first())

    async def _purchase_retry(self, book_id: str, now: float) -> str | None:
        """Period key for a retry when the latest scheduled purchase bought nothing, else None.

        Without this, a purchase whose orders all expired (no price in time, a feed outage) leaves
        the cash idle until the next period, a week or a month later."""
        async with self.sf() as s:
            last = (await s.execute(select(Decision).where(
                Decision.book_id == book_id, Decision.kind == "scheduled_purchase")
                .order_by(Decision.created_at.desc(), Decision.id.desc()).limit(1))).scalars().first()
            if last is None or last.status not in ("executed", "deferred", "expired", "failed"):
                return None  # decided/hold (nothing to buy) and skipped (desk said no) are final
            if now - last.created_at < PURCHASE_RETRY_AFTER_S:
                return None
            if (await s.execute(select(PaperFill.id).where(PaperFill.decision_id == last.id).limit(1))).first():
                return None
            statuses = set((await s.execute(select(PaperOrder.status).where(
                PaperOrder.decision_id == last.id))).scalars())
        if statuses & {"pending", "claimed"}:
            return None
        if statuses and "expired" not in statuses:
            return None  # every order was refused (e.g. less than one share): trying again changes nothing
        base, _, n = last.event_key.partition(":retry")
        tries = int(n) if n.isdigit() else 0
        if tries >= MAX_PURCHASE_RETRIES or ":purchase:" not in base:
            return None
        return f"{base.split(':purchase:', 1)[1]}:retry{tries + 1}"

    async def _data_note(self, market: str) -> str:
        """Why a market has no data yet, from the data service's own heartbeat."""
        service = "marketdata" if market == "crypto" else "stocks"
        async with self.sf() as s:
            hb = await s.get(Heartbeat, service)
        info = ((hb.info or {}).get(market) if hb else None) or {}
        if isinstance(info, dict) and info.get("status") not in (None, "ok"):
            return f"no {CATALOG[market].label} market data ({info.get('reason') or info.get('status')})"
        return "needs market data"

    async def _last_contribution(self, book_id: str) -> float | None:
        from trading_ai.core.models import CashMovement

        async with self.sf() as s:
            return (await s.execute(select(func.max(CashMovement.requested_at)).where(
                CashMovement.book_id == book_id, CashMovement.kind == "contribution"))).scalar()

    async def _values(self, book_id: str) -> dict[str, float]:
        async with self.sf() as s:
            out = {}
            for p in (await s.execute(select(BookPosition).where(BookPosition.book_id == book_id,
                                                                 BookPosition.qty != 0))).scalars():
                out[p.symbol] = p.qty * ((await _mark(s, p.symbol)) or p.avg_price)  # negative for a short
            return out

    # ------------------------------------------------------------------ loop
    async def scan(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for book, cfg in await self._books():
            if isinstance(cfg, TradingConfig):
                out[book.id] = await self.scan_trading(book, cfg)
            else:
                out[book.id] = await self.scan_investing(book, cfg)
        self.stats["last_scan"] = {"ts": self.clock(), "books": out}
        return out

    async def work(self, max_jobs: int = 5) -> int:
        n = 0
        for _ in range(max_jobs):
            job = await jobs.claim(self.sf, self.worker, self.cfg.desk.job_lease_seconds, ("decision",))
            if job is None:
                break
            try:
                did = int((job.payload or {})["decision_id"])
                await self._expire_if_stale(did)
                try:
                    d = await self.desk.run(did)
                except AwaitingReview:
                    await jobs.snooze(self.sf, job, self.worker, 45)  # Grok Bot review pending: check again soon
                    continue
                await jobs.complete(self.sf, job.id, self.worker, {"status": d.status, "action": d.action})
                n += 1
            except Exception as e:  # the job is retried with back-off; steps already stored are reused
                log.exception("decision job %s failed", job.key)
                await jobs.fail(self.sf, job, self.worker, f"{type(e).__name__}: {e}", min(600, 30 * 2 ** job.attempts))
                await report_incident(self.sf, SERVICE, "warning", "decision_job_failed", f"{job.key}: {e}")
        return n

    async def _expire_if_stale(self, did: int) -> None:
        async with self.sf() as s:
            d = await s.get(Decision, did)
            if d is None or d.status not in ("queued", "running") or d.kind != "trade_entry":
                return
            interval = int((d.trigger or {}).get("interval_min", 60))
            limit = interval * 60 if d.status == "queued" else max(2 * interval * 60, 3600)
            if self.clock() - d.created_at > limit:
                d.status, d.action = "expired", "skip"
                d.final = {"rationale": "event expired before the desk could review it (worker was down)"}
                d.decided_at = self.clock()
                await s.commit()

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(30)
            await beat(self.sf, SERVICE, status="working", info={"desk": {"working": True}})

    async def run_forever(self) -> None:
        log.info("desk scheduler started (worker %s)", self.worker)
        while True:
            ka = asyncio.create_task(self._keepalive())  # a long decision never looks like a dead process
            try:
                await self.scan()
                done = await self.work()
                dm = self.stats.get("desk_models")
                if isinstance(dm, dict) and dm.get("provider") == "grok_bot":
                    dm.update(await connection_state(self.sf), checked_at=self.clock())
                await beat(self.sf, SERVICE, info={"desk_models": self.stats.get("desk_models"),
                                                   "desk": {"jobs_done": done, "scan": self.stats.get("last_scan"),
                                                            "xai_configured": bool(self.desk.caller.xai and
                                                                                   self.desk.caller.xai.configured)}})
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await report_incident(self.sf, SERVICE, "error", "desk_loop_error", str(e)[:1000])
            finally:
                ka.cancel()
            await asyncio.sleep(self.cfg.desk.scan_seconds)

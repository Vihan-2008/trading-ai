"""The executor loop. Phase 1: copy committed paper fills into *shadow* proposals and record them. Nothing is sent.

Each loop:
  1. read stop signals from the main database (kill switch, trading paused, dashboard halt requests) and turn each
     into a halt in the private journal. Rows in the main database can only stop or shrink live trading. A paper
     book sold, reset or removed by its owner never touches real money: the real-money copy keeps what it holds
     (journal.keep_all), and only a real-money sale sells it;
  2. check the dashboard's sell requests (a one-time code per book, section 5.6) and run open sales: a verified sale
     halts the book and sells everything it holds, kept holdings included;
  3. for every live book whose effective stage is at least shadow, copy new paper fills of its source book;
  4. level check: close a shadow position whose paper source no longer holds the symbol;
  5. loss breakers;
  6. publish the read-only projection (live_view_*) for the dashboard.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import (
    Book,
    BookControl,
    BookPosition,
    BookSnapshot,
    Heartbeat,
    LiveHaltRequest,
    LiveSellRequest,
    LiveViewBook,
    LiveViewOrder,
    LiveViewStatus,
    PaperFill,
    PaperOrder,
    SystemState,
)
from trading_ai.core.ops import KILL_SWITCH, TRADING_PAUSED
from trading_ai.core.timeutil import now_ts, utc_day
from trading_ai.live import MAX_SUPPORTED_STAGE, lowest_stage
from trading_ai.live.broker.base import BrokerAdapter
from trading_ai.live.journal import SELL_MAX_FAILURES, Journal, JournalError, Proposal
from trading_ai.live.limits import LIVE_BOOKS, LiveLimits, MarketLimits, source_book
from trading_ai.live.mirror import (
    PaperFillIn,
    Sized,
    client_order_id,
    invalid,
    kind,
    size_entry,
    size_exit,
    size_level_exit,
    to_decimal,
)
from trading_ai.live.readiness import paper_evidence, readiness
from trading_ai.live.sellcode import (
    ACCEPT_STEPS,
    CODE_RE,
    EXPIRED_STEPS,
    SellCodeStore,
    matching_step,
    sale_deadline,
)

log = logging.getLogger(__name__)

RISK_HEARTBEAT_MAX_AGE_S = 120.0
FILLS_PER_LOOP = 200
VIEW_ORDERS = 50
ZERO = Decimal(0)
SENDING_STAGES = ("approve", "autonomous")
RESET_CURSOR = "controls:paper_reset"  # journal cursor over applied paper reset/remove controls
SELL_BATCH = 10  # dashboard sell requests read per loop
SELL_ACTIONS = ("sell_all", "remove")
SALE_REASON = {"sell_all": "sold from the dashboard", "remove": "removed from the dashboard",
               "flatten": "sold from the server"}
ALL_LIVE_BOOKS = frozenset(b for ids in LIVE_BOOKS.values() for b in ids)


def _f(d: Decimal | None) -> float | None:
    return None if d is None else float(d)


class Executor:
    def __init__(self, limits: LiveLimits, limits_hash: str, journal: Journal, sf: SessionFactory,
                 brokers: dict[str, BrokerAdapter], image_commit: str, now: Any = now_ts,
                 sell_codes: SellCodeStore | None = None):
        self.limits, self.limits_hash, self.journal, self.sf = limits, limits_hash, journal, sf
        self.brokers, self.image_commit, self.now = brokers, image_commit, now
        self.sell_codes = sell_codes  # None: no sell code can be checked, so every dashboard sale is refused

    # ------------------------------------------------------------ stages
    def stage(self, book: str) -> str:
        """Lowest of: what this build supports, what the limits file allows, and the arming record (Phase 2+; none
        exists yet, so no book can be above shadow). A halt stops entries but does not change the stage."""
        ml = self.limits.markets[self.limits.market_of_book(book)]
        if not ml.enabled or book not in ml.books:
            return "off"
        stage = lowest_stage(MAX_SUPPORTED_STAGE, ml.max_stage, "shadow")
        if stage in SENDING_STAGES:  # belt and braces: this build has no way to send an order
            raise RuntimeError("this build of the executor cannot send orders")
        return stage

    def books(self) -> list[tuple[str, str, MarketLimits]]:
        return [(m, b, ml) for m, ml in self.limits.markets.items() for b in LIVE_BOOKS[m] if b in ml.books]

    # ------------------------------------------------------------ one loop
    async def step(self) -> dict[str, Any]:
        now = self.now()
        out: dict[str, Any] = {"halts": 0, "proposals": 0}
        async with self.sf() as s:
            out["halts"] += await self._stop_signals(s, now)
            out["halts"] += await self._paper_resets(s, now)
            # Selling never waits for the paper risk service: it only reduces real-money exposure.
            out["halts"] += await self._sell_requests(s, now)
            out["proposals"] += await self._run_sales(s, now)
            risk_ok = await self._risk_alive(s, now)
            for market, book, ml in self.books():
                if self.stage(book) == "off":
                    continue
                self.journal.ensure_shadow_book(book, ml.max_allocated, now)
                out["proposals"] += await self._copy_fills(s, market, book, ml, risk_ok, now)
                if risk_ok:
                    out["proposals"] += await self._level_check(s, market, book, ml, now)
                out["halts"] += self._breakers(book, ml, now)
            await self._project(s, now)
            await s.commit()
        return out

    async def _stop_signals(self, s: AsyncSession, now: float) -> int:
        n = 0
        for key, why in ((KILL_SWITCH, "the paper kill switch is on"), (TRADING_PAUSED, "paper trading is paused")):
            row = await s.get(SystemState, key)
            if row is not None and isinstance(row.value, dict) and row.value.get("active"):
                # One halt per activation; resetting the paper flag does not resume live (a human runs `resume`).
                n += self.journal.halt("all", why, key, now, source_ref=f"{key}:{row.updated_at!r}")
        valid = {b for ids in LIVE_BOOKS.values() for b in ids} | {"all"}
        reqs = list((await s.execute(select(LiveHaltRequest).where(LiveHaltRequest.status == "pending")
                                     .order_by(LiveHaltRequest.id).limit(100))).scalars())
        for r in reqs:
            if r.scope in valid:
                n += self.journal.halt(r.scope, "stopped from the dashboard", "dashboard", now, source_ref=f"req:{r.id}")
                r.status = "applied"
            else:
                r.status = "rejected"
            r.applied_at = now
        if reqs:  # commit now: never hold the main database's write lock through the rest of the step (SQLite)
            await s.commit()
        return n

    async def _paper_resets(self, s: AsyncSession, now: float) -> int:
        """A paper book reset or removed by its owner drops its holdings without selling them. Real money is
        separate: its copy keeps what it holds (marked kept), so the empty paper book never turns into real sells,
        and it is not halted."""
        cur = self.journal.cursor(RESET_CURSOR)
        if cur is None:  # start after the newest control that exists now
            newest = (await s.execute(select(func.max(BookControl.id)))).scalar()
            self.journal.start_cursor(RESET_CURSOR, int(newest or 0), now)
            return 0
        rows = (await s.execute(select(BookControl.id, BookControl.book_id, BookControl.action, BookControl.status)
                                .where(BookControl.id > cur, BookControl.action.in_(("reset", "remove")))
                                .order_by(BookControl.id).limit(100))).all()
        n = 0
        for r in rows:
            if r.status == "pending":  # a reset can wait (an order being filled): never move past it until it is done
                break
            live = f"live:{r.book_id}"
            if r.status == "applied" and any(live == b for _m, b, _ml in self.books()):
                why = "the paper book was reset by hand" if r.action == "reset" else "the paper book was removed by hand"
                n += self.journal.keep_all(live, why, now)
            self.journal.advance(RESET_CURSOR, int(r.id))
        return n

    # ------------------------------------------------------------ selling with a one-time code (section 5.6)
    def _configured(self) -> dict[str, tuple[str, MarketLimits]]:
        return {b: (m, ml) for m, b, ml in self.books() if self.stage(b) != "off"}

    async def _sell_requests(self, s: AsyncSession, now: float) -> int:
        """Check each pending dashboard sell request once. The code is blanked from the main database whatever the
        outcome, and the outcome is kept in the journal under the request key, so a resent row sells nothing more."""
        rows = list((await s.execute(select(LiveSellRequest).where(LiveSellRequest.status == "pending")
                                     .order_by(LiveSellRequest.id).limit(SELL_BATCH))).scalars())
        if not rows:
            return 0
        configured, n = self._configured(), 0
        for r in rows:
            code, r.code = str(r.code or ""), None
            status, reason, halts = self._check_sell(str(r.request_key or ""), str(r.book or ""),
                                                     str(r.action or ""), code, configured, now)
            r.status, r.reason, r.applied_at = status, (reason or None) and reason[:200], now
            n += halts
        await s.commit()  # the codes leave the main database now, not at the end of the loop
        return n

    def _check_sell(self, raw_key: str, book: str, action: str, code: str,
                    configured: dict[str, tuple[str, MarketLimits]], now: float) -> tuple[str, str | None, int]:
        """(status, reason, halts) for one request, following section 5.6 steps 1-7."""
        try:
            key = str(uuid.UUID(raw_key))
        except ValueError:
            return "rejected", "bad request", 0
        prior = self.journal.sell_request(key)
        if prior is not None:  # the same request again: the same answer, never a second sale
            return str(prior["outcome"]), prior["reason"] or ("selling" if prior["outcome"] == "accepted" else None), 0

        def refuse(outcome: str, why: str) -> tuple[str, str | None, int]:
            self.journal.note_sell_outcome(key, book[:32], action[:12], outcome, why, now)
            return outcome, why, 0

        if action not in SELL_ACTIONS or book not in ALL_LIVE_BOOKS or not CODE_RE.fullmatch(code):
            return refuse("rejected", "bad request")
        if book not in configured:
            return refuse("rejected", "this portfolio is not set up for real money")
        if self.journal.sell_locked():
            return refuse("rejected", "selling from the dashboard is locked; unlock it on the server")
        secret = self.sell_codes.get(book) if self.sell_codes is not None else None
        if secret is None:
            return refuse("rejected", "no sell code is set for this portfolio")
        step = matching_step(secret, code, now, ACCEPT_STEPS)
        last = self.journal.last_sell_step(book)
        if step is not None and (last is None or step > last):
            try:
                self.journal.accept_sale(key, book, action, step, "dashboard", sale_deadline(configured[book][0], now),
                                         now)
            except JournalError:
                return refuse("expired", "that code was already used; enter the next one")
            halted = self.journal.halt(book, SALE_REASON[action], "sale", now, source_ref=f"sell:{key}")
            log.warning("dashboard %s accepted for %s", action, book)
            return "accepted", "selling", int(halted)
        if step is not None or matching_step(secret, code, now, EXPIRED_STEPS) is not None:
            return refuse("expired", "the code had expired or was already used; enter the current code")
        left, newly_locked = self.journal.wrong_code(key, book, action, now)
        halts = 0
        if newly_locked:  # five wrong codes in 24 hours: stop everything until a person looks
            halts += self.journal.halt("all", "too many wrong sell codes", "sell_lock", now,
                                       source_ref=f"sell_lock:{key}")
            log.error("dashboard selling locked after %d wrong sell codes; all real-money books halted",
                      SELL_MAX_FAILURES)
        return "rejected", "wrong code" if left else "wrong code; selling from the dashboard is now locked", halts

    async def _run_sales(self, s: AsyncSession, now: float) -> int:
        """Sell everything an open sale's book holds, kept holdings included, with collared reduce-only exits. Phase
        1 records each exit as shadow_logged at once. A symbol with no usable price waits until the deadline, then
        the sale ends as partly sold. It never resumes the book."""
        configured, n = self._configured(), 0
        for sale in self.journal.open_sales():
            book, key, action = str(sale["book"]), str(sale["sale_key"]), str(sale["action"])
            self.journal.halt(book, SALE_REASON[action], "sale", now, source_ref=f"sell:{key}")  # no-op once halted
            sold: set[str] = set(json.loads(sale["sold"]))
            unsold: list[str] = []
            if book in configured:
                market, ml = configured[book]
                src = source_book(book)
                for sym, (qty, _cost) in sorted(self.journal.positions(book).items()):
                    ref = (await s.execute(select(PaperFill.price).where(PaperFill.book_id == src,
                                                                         PaperFill.symbol == sym)
                                           .order_by(PaperFill.id.desc()).limit(1))).scalar()
                    price = to_decimal(ref)
                    if price is None or price <= 0:
                        unsold.append(sym)
                        continue
                    sized = replace(size_level_exit(qty, price, ml, await self.brokers[market].instrument(sym)),
                                    reason=SALE_REASON[action])
                    n += self._record(book, None, None, f"sell:{key}:{sym}", sym, "sell", sized, now)
                    if self.journal.positions(book).get(sym, (ZERO, ZERO))[0] > 0:
                        unsold.append(sym)
                    else:
                        sold.add(sym)
            else:
                unsold = sorted(self.journal.positions(book))
            state = "sold" if not unsold else ("partly_sold" if now >= float(sale["deadline"]) else "selling")
            self.journal.sale_progress(int(sale["id"]), sorted(sold), unsold, state, now)
        return n

    def _sell_view(self, book: str, now: float) -> dict[str, Any]:
        sale = self.journal.last_sale(book)
        return {
            "code_set": self.sell_codes is not None and self.sell_codes.has(book),
            "locked": self.journal.sell_locked(),
            "tries_left": self.journal.sell_tries_left(now),
            "sale": None if sale is None else {
                "action": sale["action"], "state": sale["state"], "started_at": sale["started_at"],
                "deadline": sale["deadline"], "finished_at": sale["finished_at"],
                "sold": json.loads(sale["sold"]), "unsold": json.loads(sale["unsold"])},
        }

    async def _risk_alive(self, s: AsyncSession, now: float) -> bool:
        hb = await s.get(Heartbeat, "risk")
        return hb is not None and now - float(hb.ts) <= RISK_HEARTBEAT_MAX_AGE_S

    async def _copy_fills(self, s: AsyncSession, market: str, book: str, ml: MarketLimits, risk_ok: bool,
                          now: float) -> int:
        src = source_book(book)
        cur = self.journal.cursor(src)
        if cur is None:  # start after the newest paper fill that exists now: history is never replayed
            newest = (await s.execute(select(func.max(PaperFill.id)))).scalar()
            self.journal.start_cursor(src, int(newest or 0), now)
            return 0
        rows = (await s.execute(
            select(PaperFill.id, PaperFill.book_id, PaperFill.symbol, PaperFill.side, PaperFill.qty, PaperFill.price,
                   PaperFill.notional, PaperFill.effect, PaperFill.ts, PaperOrder.purpose)
            .outerjoin(PaperOrder, PaperOrder.id == PaperFill.order_id)
            .where(PaperFill.book_id == src, PaperFill.id > cur).order_by(PaperFill.id).limit(FILLS_PER_LOOP)
        )).all()
        src_book = await s.get(Book, src)
        broker = self.brokers[market]
        n = 0
        for r in rows:
            f = PaperFillIn(int(r.id), str(r.book_id), str(r.symbol)[:48], str(r.side), to_decimal(r.qty) or ZERO,
                            to_decimal(r.price) or ZERO, to_decimal(r.notional) or ZERO,
                            r.effect if r.effect in ("open", "close") else (None if r.effect is None else "bad"),
                            float(r.ts) if to_decimal(r.ts) is not None else float("nan"),
                            r.purpose if isinstance(r.purpose, str) else None)
            k, leg = kind(f), "entry"
            bad = invalid(f)
            if bad:
                sized = Sized("rejected_by_gate", bad)
            elif k == "human_flatten":
                self.journal.keep_all(book, "the paper book was sold by hand", now)
                sized, leg = Sized("not_mirrored", "sold by hand on paper: real money keeps what it holds"), "exit"
            elif k == "not_copied":
                sized = Sized("not_mirrored", "short selling and Lab trades are never copied to real money")
            elif k == "entry":
                sized = await self._entry(s, book, src, src_book, ml, f, risk_ok, now)
            else:
                leg = "exit"
                before = await self._paper_position_before(s, src, f)
                held = self.journal.positions(book).get(f.symbol, (ZERO, ZERO))[0]
                held = max(ZERO, held - self.journal.kept(book).get(f.symbol, ZERO))  # kept holdings are never sold
                sized = size_exit(f, before, held, ml, await broker.instrument(f.symbol))
            n += self._record(book, src, f.id, leg, f.symbol, f.side if f.side in ("buy", "sell") else "buy", sized, now)
        return n

    async def _entry(self, s: AsyncSession, book: str, src: str, src_book: Book | None, ml: MarketLimits,
                     f: PaperFillIn, risk_ok: bool, now: float) -> Sized:
        halts = self.journal.halts_for(book)
        if halts:
            return Sized("rejected_by_gate", f"halted: {halts[0].reason}")
        if f.symbol not in ml.books[book].symbols:
            return Sized("rejected_by_gate", "symbol is not on the live list")
        if src_book is None or src_book.status != "active":  # not copied; real money is not halted for it
            return Sized("rejected_by_gate", "the paper book is not active")
        if not risk_ok:
            return Sized("rejected_by_gate", "the paper risk service is not running")
        sb = self.journal.shadow_book(book) or {"cash": ZERO, "allocated": ZERO, "realized": ZERO}
        deployed = self.journal.deployed(book)
        live_equity = sb["cash"] + deployed
        eq = (await s.execute(select(BookSnapshot.equity).where(BookSnapshot.book_id == src, BookSnapshot.ts <= f.ts)
                              .order_by(BookSnapshot.ts.desc()).limit(1))).scalar()
        if eq is None:
            eq = (await s.execute(select(BookSnapshot.equity).where(BookSnapshot.book_id == src)
                                  .order_by(BookSnapshot.ts.desc()).limit(1))).scalar()
        usage = self.journal.usage(book, utc_day(now))
        inst = await self.brokers[self.limits.market_of_book(book)].instrument(f.symbol)
        return size_entry(f, to_decimal(eq), live_equity, ml, usage, deployed, sb["cash"], inst, now - f.ts)

    async def _paper_position_before(self, s: AsyncSession, src: str, f: PaperFillIn) -> Decimal:
        rows = (await s.execute(select(PaperFill.side, func.sum(PaperFill.qty)).where(
            PaperFill.book_id == src, PaperFill.symbol == f.symbol, PaperFill.id < f.id).group_by(PaperFill.side))).all()
        total = ZERO
        for side, q in rows:
            d = to_decimal(q) or ZERO
            total += d if side == "buy" else -d
        return total

    def _record(self, book: str, src: str | None, fill_id: int | None, leg: str, symbol: str, side: str,
                sized: Sized, now: float) -> int:
        p = Proposal(client_order_id(book, fill_id, leg), book, fill_id, leg, symbol, side, sized.qty, sized.notional,
                     sized.limit_price, sized.ref_price, sized.state, sized.reason, self.stage(book),
                     self.limits_hash, self.image_commit, now, utc_day(now))
        try:
            return int(self.journal.record(p, src))
        except JournalError as e:  # the shadow ledger refused it: keep the refusal, never the order
            log.warning("journal refused %s: %s", p.cid, e)
            refused = Proposal(p.cid, book, fill_id, leg, symbol, side, ZERO, ZERO, None, None, "rejected_by_gate",
                               f"refused by the journal: {e}", p.stage, p.limits_hash, p.image_commit, now, p.day)
            return int(self.journal.record(refused, src))

    async def _level_check(self, s: AsyncSession, market: str, book: str, ml: MarketLimits, now: float) -> int:
        if any(h.suspends_level_check for h in self.journal.halts_for(book)):
            return 0
        src = source_book(book)
        held = self.journal.positions(book)
        if not held:
            return 0
        paper = {r.symbol: float(r.qty) for r in (await s.execute(
            select(BookPosition.symbol, BookPosition.qty).where(BookPosition.book_id == src))).all()}
        # A reset committed after the loop's first look is seen here, because the positions were read first.
        await self._paper_resets(s, now)
        kept = self.journal.kept(book)
        cursor = self.journal.cursor(src)
        n = 0
        for sym, (qty, _cost) in held.items():
            qty = qty - kept.get(sym, ZERO)  # what the owner keeps is never sold by the level check
            if paper.get(sym, 0.0) > 0 or qty <= 0:
                continue
            ref = (await s.execute(select(PaperFill.price).where(PaperFill.book_id == src, PaperFill.symbol == sym)
                                   .order_by(PaperFill.id.desc()).limit(1))).scalar()
            price = to_decimal(ref)
            if price is None or price <= 0:
                continue
            sized = size_level_exit(qty, price, ml, await self.brokers[market].instrument(sym))
            n += self._record(book, None, None, f"level:{sym}:{cursor}", sym, "sell", sized, now)
        return n

    def _breakers(self, book: str, ml: MarketLimits, now: float) -> int:
        day = utc_day(now)
        sb = self.journal.shadow_book(book)
        n = 0
        if ml.max_daily_loss > 0 and -self.journal.usage(book, day)["realized_today"] >= ml.max_daily_loss:
            n += self.journal.halt(book, "daily loss cap reached", "breaker", now, source_ref=f"daily:{book}:{day}")
        if sb is not None and ml.max_total_loss > 0 and -sb["realized"] >= ml.max_total_loss:
            n += self.journal.halt(book, "total loss cap reached", "breaker", now, source_ref=f"total:{book}")
        losses = self.journal.consecutive_losses(book)
        if ml.max_consecutive_losses > 0 and losses >= ml.max_consecutive_losses:
            last = self.journal.recent(1)
            ref = last[0]["id"] if last else 0
            n += self.journal.halt(book, f"{losses} losing trades in a row", "breaker", now,
                                   source_ref=f"losses:{book}:{ref}")
        return n

    # ------------------------------------------------------------ read-only projection for the dashboard
    async def _project(self, s: AsyncSession, now: float) -> None:
        await upsert(s, LiveViewStatus, [{"id": 1, "seen_at": now, "image_commit": self.image_commit[:64],
                                          "limits_hash": self.limits_hash, "max_supported_stage": MAX_SUPPORTED_STAGE}],
                     ["id"], ["seen_at", "image_commit", "limits_hash", "max_supported_stage"])
        listed = []
        day = utc_day(now)
        for market, book, ml in self.books():
            listed.append(book)
            usage = self.journal.usage(book, day)
            stats = self.journal.proposal_stats(book)
            halts = self.journal.halts_for(book)
            paper = await paper_evidence(s, source_book(book))
            row = {
                "id": book, "market": market, "source_book": source_book(book), "currency": ml.currency,
                "stage": self.stage(book), "enabled": ml.enabled,
                "halted_reason": halts[0].reason if halts else None,
                "caps": {k: _f(getattr(ml, k)) for k in ("max_allocated", "max_order_notional",
                         "max_buy_notional_per_day", "max_deployed", "max_daily_loss", "max_total_loss")}
                | {"max_orders_per_day": ml.max_orders_per_day},
                "usage": {"orders_today": usage["orders_today"], "buy_notional_today": _f(usage["buy_notional_today"]),
                          "deployed": _f(self.journal.deployed(book))},
                "positions": [{"symbol": sym, "qty": _f(q), "cost": _f(c)}
                              for sym, (q, c) in sorted(self.journal.positions(book).items())],
                "readiness": readiness(source_book(book).split(":")[0], paper, stats, now),
                "sell": self._sell_view(book, now),
                "updated_at": now,
            }
            await upsert(s, LiveViewBook, [row], ["id"], [k for k in row if k != "id"])
        stale_books = LiveViewBook.id.not_in(listed) if listed else LiveViewBook.id.is_not(None)
        await s.execute(delete(LiveViewBook).where(stale_books))
        recent = self.journal.recent(VIEW_ORDERS)
        if recent:
            await upsert(s, LiveViewOrder, [{
                "id": r["id"], "book": r["book"], "symbol": r["symbol"], "side": r["side"], "qty": float(r["qty"]),
                "notional": float(r["notional"]), "limit_price": None if r["limit_price"] is None else float(r["limit_price"]),
                "state": r["state"], "reason": r["reason"], "created_at": r["created_at"],
            } for r in recent], ["id"], ["state", "reason"])
            await s.execute(delete(LiveViewOrder).where(LiveViewOrder.id < recent[-1]["id"]))


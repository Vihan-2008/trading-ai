"""The ledger's side of the Strategy Lab's paper sleeve (docs/LAB_GATE_EVAL.md, phase B).

A confirmed Lab finding trades only in `lab:<market>`: a trading book with no user settings, so the desk's stops
and exits never touch a Lab holding and the other way round. Called only by LedgerService, which owns every
balance. This module decides:

* funding: cash moves between `trading:<m>` and `lab:<m>` as ledger-only transfers, written as applied in the
  same transaction as the balance change (at most one top-up and one sweep a day);
* status: the lab book follows its trading book (paused, disabled, active) and is disabled while Lab trading is
  switched off for the market;
* order checks: a lab book accepts only Lab entries for an active finding, reduce-only exits of what that finding
  owns, the ledger's own stops, closes and flattens; Lab orders are refused anywhere else;
* entry size: what is left of the finding's capital (modes/lab_sleeve.py), whatever the order asked for;
* ownership: which finding owns each lab holding, and every lab fill's finding, written in the fill transaction;
* backstop: holdings are closed when their finding is no longer active, Lab trading is off, the research service
  has gone quiet, or nothing owns them;
* pair trades (crypto, where market_limits.yaml switches `lab_short` on): both legs of a gate-confirmed pair open in
  one transaction, scaled together to fit every cap, or neither opens. A leg whose partner is gone is closed, and
  the pair is closed together when it loses `stop_loss_pct` of the money in it (no per-leg stops: they would break
  the hedge).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.db import insert_ignore
from trading_ai.core.models import (
    Book,
    BookPosition,
    CashMovement,
    Heartbeat,
    LabFill,
    LabFinding,
    LabPosition,
    PaperFill,
    PaperOrder,
)
from trading_ai.core.ops import KILL_SWITCH, TRADING_PAUSED, flag_active, report_incident
from trading_ai.core.timeutil import utc_day
from trading_ai.markets.catalog import CATALOG
from trading_ai.modes.lab_sleeve import (
    COOLDOWN_BARS,
    EXIT_SIDES,
    LS_TOOLS,
    MARKETS,
    MAX_LAB_LOSS_PCT,
    MIN_TRANSFER,
    PAIR_ASK_TOLERANCE,
    PAIR_EXIT_GRACE_S,
    PAIR_TOLERANCE,
    SLEEVE_SLACK,
    STALE_RESEARCH_BARS,
    SWEEP_ABOVE,
    TOP_UP_BELOW,
    TRADABLE_TOOLS,
    bars_to_seconds,
    effective_mult,
    finding_capital,
    is_lab_book,
    lab_book_id,
    leg_ratio,
    order_key,
    pair_of,
    parse_order_key,
    partner_of,
    slot,
    tradable,
    trading_book_of,
)
from trading_ai.modes.requests import lab_mode
from trading_ai.portfolio.ledger import DUST
from trading_ai.portfolio.signed import buying_power
from trading_ai.risk.mode_engine import SHORT_ENTRY

if TYPE_CHECKING:
    from trading_ai.risk.ledger_service import LedgerService

RESEARCH_SERVICE = "research"
OPEN = ("pending", "claimed")


def close_key(book_id: str, symbol: str, now: float, n: int = 0) -> str:
    """The ledger's close of a lab holding: one at a time, numbered within the UTC day so that a close refused
    (its reason went away before it was processed) never blocks a later one that day."""
    base = f"labclose:{book_id}:{symbol}:{utc_day(now)}"
    return base if n <= 0 else f"{base}:{n}"


def is_close_key(key: str, book_id: str, symbol: str, created_at: float) -> bool:
    base = close_key(book_id, symbol, created_at)
    if key == base:
        return True
    tail = key[len(base) + 1:] if key.startswith(base + ":") else ""
    return tail.isdigit() and int(tail) > 0


@dataclass
class Sleeve:
    market: str
    trading: Book | None
    lab: Book | None
    trading_equity: float
    trading_free: float
    lab_equity: float
    lab_free: float
    lab_contributed: float
    values: dict[str, float]  # lab holding values by symbol
    n_active: int
    mode: str

    @property
    def combined(self) -> float:
        return self.trading_equity + self.lab_equity

    @property
    def over_loss_cap(self) -> bool:
        """The lab book's result since it started (transfers excluded) is below the ledger's loss cap."""
        return self.lab is not None and self.lab_equity - self.lab_contributed <= -MAX_LAB_LOSS_PCT * self.combined

    @property
    def target(self) -> float:
        """What the lab book should hold in all: one slot per active finding (at most 10% of the two books)."""
        if self.mode != "auto" or self.n_active <= 0:
            return 0.0
        return slot(self.combined, self.n_active) * self.n_active


class LabLedger:
    def __init__(self, svc: LedgerService) -> None:
        self.svc = svc
        # ids of the two legs of the pair being opened in the current transaction (cleared by process_one)
        self.pairing: set[int] = set()

    # ------------------------------------------------------------------ state
    async def sleeve(self, s: AsyncSession, market: str, now: float) -> Sleeve:
        trading = await s.get(Book, f"trading:{market}")
        lab = await s.get(Book, lab_book_id(market))
        t = await self.svc.book_state(s, trading, now) if trading else None
        lb = await self.svc.book_state(s, lab, now) if lab else None
        n = await s.scalar(select(func.count(LabFinding.id)).where(LabFinding.market == market,
                                                                   LabFinding.state == "active"))
        return Sleeve(
            market=market, trading=trading, lab=lab,
            trading_equity=t["equity"] if t else 0.0, trading_free=t["buying_power"] if t else 0.0,
            lab_equity=lb["equity"] if lb else 0.0, lab_free=lb["buying_power"] if lb else 0.0,
            lab_contributed=lab.net_contributed if lab else 0.0,
            values={p["symbol"]: p["value"] for p in lb["positions"]} if lb else {},
            n_active=int(n or 0), mode=await lab_mode(s, market),
        )

    async def _lock(self, s: AsyncSession, market: str) -> None:
        if s.get_bind().dialect.name == "postgresql":  # both books, in a fixed order (as process_one locks one)
            ids = sorted((lab_book_id(market), f"trading:{market}"))
            await s.execute(select(Book.id).where(Book.id.in_(ids)).order_by(Book.id).with_for_update())

    # ------------------------------------------------------------------ funding and status
    async def funding(self) -> int:
        n = 0
        tripped: list[str] = []
        for market in MARKETS:
            async with self.svc.sf() as s:
                now = self.svc.now()
                if await s.get(Book, lab_book_id(market)) is None and not await s.scalar(
                        select(LabFinding.id).where(LabFinding.market == market, LabFinding.state == "active").limit(1)):
                    continue  # nothing to fund or follow: take no lock
                await self._lock(s, market)
                sl = await self.sleeve(s, market, now)
                if sl.trading is None:
                    continue
                await self._sync_status(s, sl, now)
                if sl.lab is not None and sl.over_loss_cap and not sl.lab.halted_reason:
                    sl.lab.halted_reason = (f"Lab loss cap: lost {sl.lab_contributed - sl.lab_equity:,.2f} "
                                            f"({MAX_LAB_LOSS_PCT:.0%} of the market's money): no new Lab entries "
                                            f"until {sl.trading.id}'s halt is reset")
                    sl.lab.updated_at = now
                    tripped.append(f"{sl.lab.id}: {sl.lab.halted_reason}")
                n += await self._fund(s, sl, now)
                await s.commit()
        for msg in tripped:
            await report_incident(self.svc.sf, "risk", "critical", "lab_loss_cap", msg)
        return n

    async def _sync_status(self, s: AsyncSession, sl: Sleeve, now: float) -> None:
        """The lab book follows its trading book; Lab trading switched off disables it."""
        if sl.lab is None or sl.trading is None:
            return
        want = sl.trading.status if sl.mode == "auto" else "disabled"
        if sl.lab.status == want:
            return
        if want != "active":
            await s.execute(update(PaperOrder).where(
                PaperOrder.book_id == sl.lab.id, PaperOrder.status == "pending", PaperOrder.reduce_only.is_(False))
                .values(status="cancelled", status_reason=f"lab book {want} (follows {sl.trading.id})",
                        processed_at=now))
        sl.lab.status, sl.lab.updated_at = want, now

    async def _fund(self, s: AsyncSession, sl: Sleeve, now: float) -> int:
        assert sl.trading is not None
        target, have, day = sl.target, sl.lab_equity, utc_day(now)
        if target > 0 and have < TOP_UP_BELOW * target:
            if (sl.trading.status != "active" or sl.trading.halted_reason or (sl.lab and sl.lab.status != "active")
                    or (sl.lab and sl.lab.halted_reason)
                    or await flag_active(s, KILL_SWITCH) or await flag_active(s, TRADING_PAUSED)):
                return 0
            amount = min(target - have, sl.trading_free)
            if amount < MIN_TRANSFER:
                return 0
            lab = sl.lab or self._create(s, sl, now)
            return int(await self._move(s, sl.trading, lab, amount, f"labfund:{sl.market}:{day}:in", now,
                                        f"Lab sleeve top-up to {target:,.2f}"))
        if sl.lab is not None and (target <= 0 or have > SWEEP_ABOVE * target):
            amount = min(have - target, sl.lab_free)
            if amount < (MIN_TRANSFER if target > 0 else 0.005):  # with nothing to trade, every cent goes back
                return 0
            # a normal sweep at most once a day; with nothing to trade, free cash goes back as it frees up
            if target > 0:
                key = f"labfund:{sl.market}:{day}:out"
            else:
                done = await s.scalar(select(func.count(CashMovement.id)).where(
                    CashMovement.idempotency_key.like(f"labfund:{sl.market}:close:%:out")))
                key = f"labfund:{sl.market}:close:{int(done or 0) + 1}"
            why = "Lab sleeve above its share" if target > 0 else "no active Lab finding, or Lab trading off"
            return int(await self._move(s, sl.lab, sl.trading, amount, key, now, why))
        return 0

    def _create(self, s: AsyncSession, sl: Sleeve, now: float) -> Book:
        assert sl.trading is not None
        book = Book(id=lab_book_id(sl.market), mode="trading", market=sl.market,
                    currency=CATALOG[sl.market].currency, status=sl.trading.status, cash=0.0, net_contributed=0.0,
                    realized_pnl=0.0, fees_paid=0.0, peak_equity=0.0, day=utc_day(now), day_start_equity=0.0,
                    day_start_contributed=0.0, created_at=now, updated_at=now)
        s.add(book)
        sl.lab = book
        return book

    async def _move(self, s: AsyncSession, src: Book, dst: Book, amount: float, key: str, now: float,
                    reason: str) -> bool:
        """A transfer applied in this transaction, with the same accounting as LedgerService._apply_transfer.
        False if `key` was already used (today's top-up or sweep is done)."""
        await s.flush()
        tid = f"lab-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:16]}"
        common = {"transfer_id": tid, "status": "applied", "requested_by": "ledger", "requested_at": now,
                  "applied_at": now, "reason": reason}
        if not await insert_ignore(s, CashMovement, {"idempotency_key": f"{key}:out", "book_id": src.id,
                                                     "kind": "transfer_out", "amount": -amount, **common},
                                   ["idempotency_key"]):
            return False
        await insert_ignore(s, CashMovement, {"idempotency_key": f"{key}:in", "book_id": dst.id,
                                              "kind": "transfer_in", "amount": amount, **common}, ["idempotency_key"])
        src.cash -= amount
        src.net_contributed -= amount
        src.peak_equity -= amount
        dst.cash += amount
        dst.net_contributed += amount
        dst.peak_equity += amount
        lab = src if is_lab_book(src.id) else dst
        # The lab book is never halted on drawdown (its findings are demoted instead); its peak restarts with
        # each funding move so a sweep after a loss does not read as a 100% drawdown.
        lab.peak_equity = max(0.0, (await self.svc.book_state(s, lab, now))["equity"])
        src.updated_at = dst.updated_at = now
        return True

    # ------------------------------------------------------------------ order checks
    async def exit_problem(self, s: AsyncSession, order: PaperOrder, book: Book, now: float) -> str | None:
        """A reduce-only order in a lab book that is not a stop or a flatten: a Lab exit or a ledger close. A long
        exits with a sell, a pair's short leg with a buy (key side `cover`)."""
        bp = await s.get(BookPosition, (book.id, order.symbol))
        held = bp.qty if bp is not None and abs(bp.qty) > DUST else 0.0
        if order.purpose == "lab_exit":
            key = parse_order_key(order.idempotency_key)
            if (order.created_by != "lab" or key is None or key[3] not in EXIT_SIDES or key[2] != order.symbol
                    or (key[3] == "sell") != (order.side == "sell")):
                return "a Lab exit needs a key lab:<finding>:<bar>:<symbol>:sell (or :cover with a buy)"
            pos = await s.get(LabPosition, (book.id, order.symbol))
            if pos is None or pos.finding_id != key[0]:
                return f"finding {key[0]} does not own the {order.symbol} holding it tries to close"
            if key[3] == "cover" and held >= 0:
                return f"nothing of {order.symbol} is held short to buy back"
            return None
        if order.purpose == "lab_close" and is_close_key(order.idempotency_key, book.id, order.symbol,
                                                          order.created_at):
            if held and order.side != ("sell" if held > 0 else "buy"):
                return "a close must sell a long or buy back a short"
            return None if await self.close_reason(s, book, order.symbol, now) else "no reason to close this holding"
        return "reduce-only exit not created by the ledger or the Lab"

    async def entry_problem(self, s: AsyncSession, order: PaperOrder, book: Book, now: float) -> str | None:
        key = parse_order_key(order.idempotency_key)
        long_entry = order.purpose == "lab_entry" and order.side == "buy" and key is not None and key[3] == "buy"
        short_entry = order.purpose == SHORT_ENTRY and order.side == "sell" and key is not None and key[3] == "short"
        if order.created_by != "lab" or key is None or key[2] != order.symbol or not (long_entry or short_entry):
            return "a lab book accepts only Lab entries (key lab:<finding>:<bar>:<symbol>:buy, or :short for a pair)"
        if order.decision_id is not None:
            return "a Lab order never references a desk decision"
        fid = key[0]
        f = await s.get(LabFinding, fid)
        if f is None or f.state != "active":
            return f"finding {fid} is not active"
        if f.market != book.market or order.symbol not in (f.symbols or []):
            return f"{order.symbol} is not one of finding {fid}'s symbols in this market"
        if f.tool in LS_TOOLS:
            if not tradable(f.tool, self.svc.limits.market(book.market).lab_short.enabled):
                return f"paper shorts for Lab pairs are not switched on for {book.market}: {f.tool} is research only"
            if pair_of(f.pairs, order.symbol) is None:
                return f"{order.symbol} is not in one of finding {fid}'s frozen pairs"
            if order.id not in self.pairing:
                return "a pair leg opens only together with its partner"
        elif f.tool not in TRADABLE_TOOLS:
            return f"{f.tool} findings are research only"
        elif short_entry:
            return "only a pair finding may sell short in a lab book"
        if await lab_mode(s, book.market) != "auto":
            return "Lab trading is switched off for this market"
        trading = await s.get(Book, trading_book_of(book.id))
        if trading is None or trading.status != "active" or trading.halted_reason:
            return f"{trading_book_of(book.id)} is not active"
        pos = await s.get(LabPosition, (book.id, order.symbol))
        bp = await s.get(BookPosition, (book.id, order.symbol))
        if pos is not None and pos.finding_id is not None and pos.finding_id != fid:
            return f"finding {pos.finding_id} already holds {order.symbol}"
        if bp is not None and abs(bp.qty) > DUST and (pos is None or pos.finding_id is None):
            return f"the unowned {order.symbol} holding is being closed first"
        if (pos is not None and pos.last_stop_ts is not None and pos.last_finding_id == fid
                and now - pos.last_stop_ts < bars_to_seconds(book.market, COOLDOWN_BARS)):
            return f"stopped out of {order.symbol} recently: waiting {COOLDOWN_BARS} bars"
        return None

    async def entry_room(self, s: AsyncSession, order: PaperOrder, book: Book, now: float) -> float | str:
        """How much more this finding may invest, or why it may not."""
        key = parse_order_key(order.idempotency_key)
        assert key is not None
        f = await s.get(LabFinding, key[0])
        assert f is not None
        sl = await self.sleeve(s, book.market, now)
        if sl.combined <= 0 or sl.lab_equity > SLEEVE_SLACK * sl.combined:
            return f"the Lab sleeve is above {SLEEVE_SLACK:.0%} of the market's money: no new entries"
        if sl.over_loss_cap or book.halted_reason:
            return book.halted_reason or "the Lab has lost its cap: no new entries"
        first = await s.scalar(select(func.min(LabFill.ts)).where(LabFill.finding_id == f.id))
        cap = finding_capital(effective_mult(f.sleeve_mult, book.market, first, now), slot(sl.combined, sl.n_active),
                              self.svc.limits.max_gross_exposure_pct)
        owned = 0.0
        for p in (await s.execute(select(LabPosition).where(LabPosition.book_id == book.id,
                                                            LabPosition.finding_id == f.id))).scalars():
            owned += abs(sl.values.get(p.symbol, 0.0))
        return cap - owned

    # ------------------------------------------------------------------ ownership (inside the fill transaction)
    async def on_fill(self, s: AsyncSession, order: PaperOrder, fill_id: int, new_qty: float, now: float) -> None:
        pos = await s.get(LabPosition, (order.book_id, order.symbol))
        key = parse_order_key(order.idempotency_key)
        if order.purpose in ("lab_entry", SHORT_ENTRY) and key is not None:
            fid: int | None = key[0]
        elif pos is not None:
            fid = pos.finding_id if pos.finding_id is not None else pos.last_finding_id
        else:
            fid = None
        if fid is not None:
            s.add(LabFill(fill_id=fill_id, finding_id=fid, book_id=order.book_id, symbol=order.symbol, ts=now))
        if pos is None:
            pos = LabPosition(book_id=order.book_id, symbol=order.symbol, updated_at=now)
            s.add(pos)
        if abs(new_qty) > DUST:
            if pos.finding_id is None:
                pos.finding_id, pos.opened_at, pos.closed_at = fid, now, None
        else:
            if pos.finding_id is not None:
                pos.last_finding_id = pos.finding_id
            pos.finding_id, pos.closed_at = None, now
            if order.purpose == "exit_stop" or (order.purpose in ("lab_close", "lab_exit")
                                                 and (order.conditions or {}).get("stop")):
                pos.last_stop_ts = now
        pos.updated_at = now

    # ------------------------------------------------------------------ backstop
    async def close_reason(self, s: AsyncSession, book: Book, symbol: str, now: float) -> str | None:
        pos = await s.get(LabPosition, (book.id, symbol))
        if pos is None or pos.finding_id is None:
            return "no Lab finding owns this holding"
        f = await s.get(LabFinding, pos.finding_id)
        if f is None or f.state != "active":
            return f"finding {pos.finding_id} is {f.state if f else 'gone'}"
        if await lab_mode(s, book.market) != "auto":
            return "Lab trading is switched off for this market"
        hb = await s.get(Heartbeat, RESEARCH_SERVICE)
        if hb is None or now - hb.ts > bars_to_seconds(book.market, STALE_RESEARCH_BARS):
            return f"the research service has been silent for {STALE_RESEARCH_BARS} bars"
        if f.tool in LS_TOOLS:
            return await self._pair_close_reason(s, book, f, symbol, now)
        return None

    async def _pair_close_reason(self, s: AsyncSession, book: Book, f: LabFinding, symbol: str,
                                 now: float) -> str | None:
        """A pair leg is closed when its partner is gone, or together with it when the pair has lost
        `stop_loss_pct` of the money in it (the hard backstop behind the rule's own exits)."""
        pair = pair_of(f.pairs, symbol)
        if pair is None:
            return f"{symbol} is not in one of finding {f.id}'s frozen pairs"
        partner = partner_of(pair, symbol)
        legs = [await s.get(BookPosition, (book.id, symbol)), await s.get(BookPosition, (book.id, partner))]
        ppos = await s.get(LabPosition, (book.id, partner))
        if legs[1] is None or abs(legs[1].qty) <= DUST or ppos is None or ppos.finding_id != f.id:
            return "its pair partner is closed"
        gross = loss = 0.0
        for bp in legs:
            assert bp is not None
            mk, stale, _ = await self.svc.mark(s, bp.symbol, now, bp.avg_price)
            if stale:  # one fresh leg against a stale one would read as an unhedged loss
                return None
            gross += abs(bp.qty * bp.avg_price)
            loss -= bp.qty * (mk - bp.avg_price)
        if gross > 0 and loss >= self.svc.limits.stop_loss_pct * gross:
            return f"pair stop: the pair lost {loss / gross:.1%} of the money in it"
        return None

    async def backstop(self) -> int:
        n = 0
        async with self.svc.sf() as s:
            now = self.svc.now()
            for book in list((await s.execute(select(Book).where(Book.id.like("lab:%")))).scalars()):
                for bp in list((await s.execute(select(BookPosition).where(BookPosition.book_id == book.id,
                                                                           BookPosition.qty != 0))).scalars()):
                    if abs(bp.qty) <= DUST:
                        continue
                    why = await self.close_reason(s, book, bp.symbol, now)
                    if why is None:
                        continue
                    busy = (await s.execute(select(PaperOrder.id).where(
                        PaperOrder.book_id == book.id, PaperOrder.symbol == bp.symbol, PaperOrder.reduce_only.is_(True),
                        PaperOrder.status.in_(OPEN)).limit(1))).first()
                    if busy:
                        continue
                    base = close_key(book.id, bp.symbol, now)
                    n_today = int(await s.scalar(select(func.count(PaperOrder.id)).where(
                        (PaperOrder.idempotency_key == base) | PaperOrder.idempotency_key.like(f"{base}:%"))) or 0)
                    row: dict[str, Any] = {
                        "idempotency_key": close_key(book.id, bp.symbol, now, n_today), "book_id": book.id,
                        "symbol": bp.symbol,
                        "side": "sell" if bp.qty > 0 else "buy", "purpose": "lab_close", "qty": None,
                        "reduce_only": True, "status": "pending", "created_by": "ledger", "created_at": now,
                        "conditions": {"reason": why, "stop": why.startswith("pair stop")}, "attempts": 0}
                    if await insert_ignore(s, PaperOrder, row, ["idempotency_key"]):
                        n += 1
            await s.commit()
        return n

    # ------------------------------------------------------------------ pair trades
    async def is_pair_entry(self, s: AsyncSession, order: PaperOrder) -> bool:
        """A new-exposure order in a lab book for a pair finding: both legs go through pair_entry together."""
        if not is_lab_book(order.book_id) or order.reduce_only:
            return False
        key = parse_order_key(order.idempotency_key)
        if key is None or key[3] not in ("buy", "short"):
            return False
        f = await s.get(LabFinding, key[0])
        return f is not None and f.tool in LS_TOOLS

    @staticmethod
    def _refuse(order: PaperOrder, why: str, now: float, status: str = "rejected") -> None:
        order.status, order.status_reason, order.processed_at = status, why, now
        order.claim_token = None
        order.risk = {**(order.risk or {}), "verdict": "reject", "reasons": [why], "pair": True}

    async def pair_entry(self, s: AsyncSession, order: PaperOrder, token: str, now: float) -> str:
        """Open both legs of a pair in this transaction or neither: claim the partner, check both, find one scale
        that fits every cap for both legs, fill the short then the long, and check the money ratio. Returns
        "filled", "deferred", "rejected", "skip" (the partner is being handled) or "pair_failed" (roll back)."""
        key = parse_order_key(order.idempotency_key)
        assert key is not None
        fid, bar, symbol, side = key
        f = await s.get(LabFinding, fid)
        book = await s.get(Book, order.book_id)
        assert f is not None
        if book is None:
            self._refuse(order, "the lab book is not funded", now)
            return "rejected"
        pair = pair_of(f.pairs, symbol)
        if pair is None:
            self._refuse(order, f"{symbol} is not in one of finding {fid}'s frozen pairs", now)
            return "rejected"
        partner = partner_of(pair, symbol)
        pkey = order_key(fid, bar, partner, "short" if side == "buy" else "buy")
        other = (await s.execute(select(PaperOrder).where(PaperOrder.idempotency_key == pkey))).scalars().first()
        if other is None or other.book_id != order.book_id:
            self._refuse(order, "a pair leg without its partner", now)
            return "rejected"
        if other.status == "claimed":
            return "skip"
        if other.status != "pending":
            self._refuse(order, f"its pair partner was {other.status}", now)
            return "rejected"
        claimed = await s.execute(update(PaperOrder).where(PaperOrder.id == other.id, PaperOrder.status == "pending")
                                  .values(status="claimed", claim_token=token, claimed_at=now,
                                          attempts=PaperOrder.attempts + 1))
        if claimed.rowcount != 1:  # type: ignore[attr-defined]
            return "skip"
        await s.refresh(other)
        legs = (order, other)
        long_o, short_o = (order, other) if side == "buy" else (other, order)
        self.pairing.update({order.id, other.id})

        def refuse_both(why: str, status: str = "rejected") -> str:
            for o in legs:
                self._refuse(o, why, now, status)
            return "rejected"

        for o in (short_o, long_o):
            bad = await self.svc._structural_problem(s, o, book)
            if bad:
                return refuse_both(f"pair {long_o.symbol}/{short_o.symbol}: {o.symbol}: {bad}")
        asks = {long_o.id: float(long_o.notional or 0.0), short_o.id: float(short_o.notional or 0.0)}
        want = leg_ratio(pair, long_o.symbol)
        if asks[short_o.id] <= 0 or abs(asks[long_o.id] / asks[short_o.id] / want - 1) > PAIR_ASK_TOLERANCE:
            return refuse_both(f"the legs asked for are not in the pair's hedge ratio ({want:.3f} long per 1 short)")
        room = await self.entry_room(s, long_o, book, now)
        if isinstance(room, str):
            return refuse_both(room)
        gross_ask = asks[long_o.id] + asks[short_o.id]
        k_room = min(1.0, room / gross_ask) if gross_ask > 0 else 0.0
        min_order = max(self.svc.limits.min_order(book.market), 1e-9)
        if k_room <= 0 or min(asks.values()) * k_room < min_order:
            return refuse_both(f"the finding already holds its share (room {max(room, 0.0):,.2f})")
        # dry runs of the pure engine: the short on the book as it is, the long as the book will be after it
        for o in legs:
            o.notional = asks[o.id] * k_room
        vs = await self.svc._order_views(s, short_o, book, now)
        ds = self.svc._decide(book, vs, now)
        vl = await self.svc._order_views(s, long_o, book, now)
        sold = ds.notional or asks[short_o.id] * k_room
        gross = vl.bv.gross_exposure + sold
        vl.bv = replace(vl.bv, gross_exposure=gross, short_exposure=vl.bv.short_exposure + sold,
                        cash=buying_power(book.cash + sold, vl.st["equity"], gross),
                        orders_last_hour=vl.bv.orders_last_hour + 1, orders_today=vl.bv.orders_today + 1)
        dl = self.svc._decide(book, vl, now)
        for o in legs:
            o.notional = asks[o.id]
        verdicts = {ds.verdict, dl.verdict}
        why = "; ".join(f"{o.symbol}: {'; '.join(d.reasons)}" for o, d in ((short_o, ds), (long_o, dl))
                        if d.verdict != "fill")
        if "reject" in verdicts or "expire" in verdicts:
            return refuse_both(f"pair {long_o.symbol}/{short_o.symbol}: {why}",
                               "rejected" if "reject" in verdicts else "expired")
        if "defer" in verdicts:
            for o in legs:
                o.status, o.status_reason, o.claim_token, o.last_checked_at = "pending", f"pair waits: {why}", None, now
                o.risk = {**(o.risk or {}), "pair_wait": why, "first_seen_at": (o.risk or {}).get("first_seen_at", now)}
            return "deferred"
        k = k_room * min((ds.notional or 0.0) / (asks[short_o.id] * k_room),
                         (dl.notional or 0.0) / (asks[long_o.id] * k_room), 1.0)
        if min(asks.values()) * k < min_order:
            return refuse_both("pair too small: one leg would be below the minimum order")
        for o in legs:
            o.notional = asks[o.id] * k
        outcomes = [await self.svc._evaluate_and_fill(s, o, now) for o in (short_o, long_o)]
        if outcomes != ["filled", "filled"]:
            return "pair_failed"
        fills = {f_.order_id: f_ for f_ in (await s.execute(select(PaperFill).where(
            PaperFill.order_id.in_([long_o.id, short_o.id])))).scalars()}
        got = fills[long_o.id].notional / fills[short_o.id].notional if fills[short_o.id].notional > 0 else 0.0
        if abs(got / want - 1) > PAIR_TOLERANCE:
            return "pair_failed"
        for o in legs:
            o.risk = {**(o.risk or {}), "pair": {"scale": round(k, 6), "asked": asks[o.id], "partner": (
                other if o is order else order).id, "ratio": round(got, 6), "hedge_ratio": round(want, 6)}}
        return "filled"

    async def refuse_pair(self, oid: int, now: float) -> None:
        """After a rolled-back pair: refuse both legs (nothing was filled, so nothing else changes)."""
        async with self.svc.sf() as s:
            order = await s.get(PaperOrder, oid)
            key = parse_order_key(order.idempotency_key) if order is not None else None
            if order is None or key is None:
                return
            f = await s.get(LabFinding, key[0])
            pair = pair_of(f.pairs if f else None, key[2])
            ids = [oid]
            if pair is not None:
                pkey = order_key(key[0], key[1], partner_of(pair, key[2]), "short" if key[3] == "buy" else "buy")
                other = (await s.execute(select(PaperOrder.id).where(PaperOrder.idempotency_key == pkey))).scalar()
                if other is not None:
                    ids.append(int(other))
            await s.execute(update(PaperOrder).where(PaperOrder.id.in_(ids), PaperOrder.status.in_(OPEN)).values(
                status="rejected", status_reason="the pair could not be opened in balance", processed_at=now,
                claim_token=None))
            await s.commit()

    async def pair_exit_wait(self, s: AsyncSession, order: PaperOrder, now: float) -> str | None:
        """A pair's strategy exit waits (at most PAIR_EXIT_GRACE_S) while its partner's exit is open and has no
        usable price, so both legs close together. Risk exits (stops, closes, flattens) never wait."""
        if not is_lab_book(order.book_id) or not order.reduce_only or order.purpose != "lab_exit":
            return None
        if now - order.created_at >= PAIR_EXIT_GRACE_S:
            return None
        key = parse_order_key(order.idempotency_key)
        f = await s.get(LabFinding, key[0]) if key is not None else None
        if f is None or f.tool not in LS_TOOLS:
            return None
        pair = pair_of(f.pairs, order.symbol)
        if pair is None:
            return None
        partner = partner_of(pair, order.symbol)
        open_exit = (await s.execute(select(PaperOrder.id).where(
            PaperOrder.book_id == order.book_id, PaperOrder.symbol == partner, PaperOrder.reduce_only.is_(True),
            PaperOrder.status.in_(OPEN)).limit(1))).first()
        if open_exit is None:
            return None
        pv, _ = await self.svc.price_view(s, partner, now)
        if pv.source != "none" and pv.observed_ts is not None and now - pv.observed_ts <= self.svc.limits.max_data_age_seconds:
            return None
        return f"waiting for {partner}'s price so the pair closes together"

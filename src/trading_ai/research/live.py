"""Paper trading of confirmed Lab findings: the research side (docs/LAB_GATE_EVAL.md, phase B).

* promote: a confirmed finding of a long-only tool, or a confirmed pairs finding with its pairs frozen where
  market_limits.yaml switches `lab_short` on, becomes active while Lab trading is on for its market and fewer than
  4 are active there. It starts on a quarter of its slot.
* marks: once per closed daily bar after its first fill, an active finding's live result from its own ledger
  fills and the closing prices (lab_marks). Never a re-simulation.
* ramp: half of its slot after 30 marks and all of it after 60, while its live returns are not below zero on
  average. The ledger also caps by time since the first fill (modes/lab_sleeve.py).
* demote: t <= -1 after 20 marks, a drawdown over twice its walk-forward worst, or two scheduled re-runs in a row
  judged over- or underfit. The ledger then closes what it holds.
* orders: the frozen rule's target weights at the last closed bar become lab_entry / lab_exit orders in
  lab:<market>. Sells first; changes under 2% of its capital are ignored; at most 15 buys an hour.
* pairs: the frozen pairs are replayed from the Lab's last bar with the frozen settings. A flat pair opens (both legs
  in one commit, split by the hedge ratio) only while the replay holds it and the gap is still between the entry
  level and the stop; a held pair closes (both legs at the same bar) when the replay no longer holds it. No top-ups.
  A pair stopped twice is dropped; with every pair dropped the finding is demoted, and after 240 bars it retires.
  Live marks include what borrowing the short legs cost.

Writes lab_findings, lab_marks and new PaperOrder rows with created_by="lab": requests the ledger checks field by
field and may resize or refuse. Reads books, positions and fills; never changes a balance.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.db import SessionFactory, insert_ignore
from trading_ai.core.models import (
    Book,
    BookPosition,
    BorrowCharge,
    Candle,
    LabFill,
    LabFinding,
    LabMark,
    LabPosition,
    PaperFill,
    PaperOrder,
)
from trading_ai.lab import gate
from trading_ai.lab import longshort as ls
from trading_ai.lab.data import BARS_PER_YEAR, DAILY
from trading_ai.lab.strategies import LAB_STRATEGIES
from trading_ai.modes.lab_sleeve import (
    LS_TOOLS,
    MAX_ACTIVE,
    MIN_CHANGE,
    PAIR_MAX_AGE_BARS,
    PAIR_MAX_STOPS,
    RAMP,
    RAMP_BARS,
    bars_to_seconds,
    effective_mult,
    finding_capital,
    lab_book_id,
    order_key,
    slot,
    tradable,
)
from trading_ai.modes.requests import lab_mode
from trading_ai.risk.limits import RiskLimits

if TYPE_CHECKING:
    from trading_ai.research.cycle import Data

log = logging.getLogger(__name__)

DEMOTE_AFTER = 20  # marks before the live t-statistic can demote a finding
DEMOTE_T = -1.0
DEMOTE_DD_MULT = 2.0  # live drawdown above this multiple of the walk-forward's worst
DEFAULT_WF_DD = 0.15  # when the walk-forward recorded none
US_ENTRY_LIFE = 4 * 86400.0  # a Friday bar is written on Saturday: the entry must live to Monday's open
BAD_RERUNS = 2
MAX_BUYS_PER_HOUR = 15
REJECT_PAUSE_DAYS = 3.0  # a refused entry is not retried for a symbol for this long
OPEN = ("pending", "claimed")
DUST = 1e-9


@dataclass
class Holding:
    qty: float
    owner: int | None


class LabTrader:
    def __init__(self, sf: SessionFactory, limits: RiskLimits, data: Callable[[str, list[str]], Any],
                 clock: Callable[[], float]):
        self.sf = sf
        self.limits = limits
        self.data = data  # Research.data: aligned closed daily bars
        self.clock = clock

    async def step(self) -> dict[str, Any]:
        promoted = await self.promote()
        out: dict[str, Any] = {"promoted": promoted, "marked": [], "demoted": [], "orders": []}
        async with self.sf() as s:
            ids = [f.id for f in (await s.execute(select(LabFinding).where(LabFinding.state == "active")
                                                  .order_by(LabFinding.id))).scalars()]
        for fid in ids:
            r = await self.follow(fid)
            for k in ("marked", "demoted", "orders"):
                if r.get(k):
                    out[k].append(r[k] if k != "orders" else {"finding": fid, "orders": r[k]})
        return out

    # ------------------------------------------------------------------ promotion
    async def promote(self) -> list[int]:
        made: list[int] = []
        now = self.clock()
        async with self.sf() as s:
            for f in list((await s.execute(select(LabFinding).where(LabFinding.state == "confirmed")
                                           .order_by(LabFinding.confirmed_at, LabFinding.id))).scalars()):
                if not self.can_trade(f) or await lab_mode(s, f.market) != "auto":
                    continue
                n = await s.scalar(select(func.count(LabFinding.id)).where(LabFinding.market == f.market,
                                                                           LabFinding.state == "active"))
                if int(n or 0) >= MAX_ACTIVE:
                    continue
                f.state, f.sleeve_mult, f.updated_at = "active", RAMP[0], now
                f.live = {"since": now}
                f.reason = "confirmed: trading on paper with a quarter of its slot"
                if f.tool in LS_TOOLS:
                    f.reason = (f"confirmed: trading {len(f.pairs or [])} pair(s) on paper with a quarter of its "
                                "slot")
                made.append(f.id)
                await s.flush()
            await s.commit()
        return made

    def can_trade(self, f: LabFinding) -> bool:
        if f.tool in LS_TOOLS and not f.pairs:
            return False
        return tradable(f.tool, self.limits.market(f.market).lab_short.enabled)

    # ------------------------------------------------------------------ money
    async def combined_equity(self, s: AsyncSession, market: str) -> float:
        """trading:<m> + lab:<m>, valued at the last daily closes (cost basis where none)."""
        total = 0.0
        for bid in (f"trading:{market}", lab_book_id(market)):
            book = await s.get(Book, bid)
            if book is None:
                continue
            total += book.cash
            for p in (await s.execute(select(BookPosition).where(BookPosition.book_id == bid,
                                                                 BookPosition.qty != 0))).scalars():
                total += p.qty * (await self.last_close(s, p.symbol) or p.avg_price)
        return total

    async def last_close(self, s: AsyncSession, symbol: str) -> float | None:
        c = (await s.execute(select(Candle.close).where(Candle.symbol == symbol, Candle.interval_min == DAILY)
                             .order_by(Candle.ts.desc()).limit(1))).scalar()
        return float(c) if c else None

    async def capital(self, s: AsyncSession, f: LabFinding, now: float) -> float:
        n = await s.scalar(select(func.count(LabFinding.id)).where(LabFinding.market == f.market,
                                                                   LabFinding.state == "active"))
        first = await s.scalar(select(func.min(LabFill.ts)).where(LabFill.finding_id == f.id))
        e = await self.combined_equity(s, f.market)
        return finding_capital(effective_mult(f.sleeve_mult, f.market, first, now), slot(e, int(n or 0)),
                               self.limits.max_gross_exposure_pct)

    # ------------------------------------------------------------------ one active finding
    async def follow(self, fid: int) -> dict[str, Any]:
        async with self.sf() as s:
            f = await s.get(LabFinding, fid)
            if f is None or f.state != "active":
                return {}
            symbols, market = list(f.symbols), f.market
        d: Data | None = await self.data(market, symbols)
        if d is None:
            return {}
        bar_ts = float(d.ts[-1])
        closes = {sym: float(d.candles[sym].close[-1]) for sym in d.setup.symbols}
        out: dict[str, Any] = {}
        async with self.sf() as s:
            f = await s.get(LabFinding, fid)
            assert f is not None
            now = self.clock()
            if await self.mark(s, f, bar_ts, closes, now):
                out["marked"] = fid
            why = await self.judge(s, f, bar_ts, now, age=int(np.sum(d.ts > f.t0)))
            if why:
                out["demoted"] = {"finding": fid, "reason": why}
            await s.commit()
        if why or not self.can_trade(f):
            return out
        async with self.sf() as s:
            if await lab_mode(s, market) != "auto":
                return out
        if f.tool in LS_TOOLS:
            out["orders"] = await self.pair_orders(fid, market, d)
            return out
        weights = self.weights(f.tool, dict(f.params), d)
        out["orders"] = await self.write_orders(fid, market, bar_ts, weights, closes)
        return out

    @staticmethod
    def weights(tool: str, params: dict[str, Any], d: Data) -> dict[str, float]:
        """The frozen rule's target at the last closed bar: each symbol's equal slot times the rule's weight."""
        strat = LAB_STRATEGIES[tool](params)
        n = len(d.setup.symbols)
        out = {}
        for sym in d.setup.symbols:
            w = strat.target_weights(d.candles[sym], BARS_PER_YEAR[d.setup.market])
            out[sym] = float(min(max(w[-1] if len(w) else 0.0, 0.0), 1.0)) / n
        return out

    async def mark(self, s: AsyncSession, f: LabFinding, bar_ts: float, closes: dict[str, float], now: float) -> bool:
        """The finding's live result at this bar's close, from its own fills. False if already marked or not yet
        trading."""
        if await s.scalar(select(LabMark.id).where(LabMark.finding_id == f.id, LabMark.bar_ts == bar_ts)) is not None:
            return False
        fills = list((await s.execute(select(PaperFill).join(LabFill, LabFill.fill_id == PaperFill.id)
                                      .where(LabFill.finding_id == f.id, PaperFill.ts <= now))).scalars())
        if not fills:
            return False
        cash, held = 0.0, dict[str, float]()
        for x in fills:
            sign = 1.0 if x.side == "buy" else -1.0
            cash -= sign * x.notional + x.fee
            held[x.symbol] = held.get(x.symbol, 0.0) + sign * x.qty
        value = 0.0
        for sym, q in held.items():
            value += q * (closes.get(sym) or await self.last_close(s, sym) or 0.0)
        borrow = await s.scalar(select(func.coalesce(func.sum(BorrowCharge.amount), 0.0)).where(
            BorrowCharge.finding_id == f.id, BorrowCharge.ts <= now))
        pnl = cash + value - float(borrow or 0.0)
        prev = (await s.execute(select(LabMark).where(LabMark.finding_id == f.id).order_by(LabMark.bar_ts.desc())
                                .limit(1))).scalars().first()
        cap = await self.capital(s, f, now)
        ret = (pnl - (prev.pnl if prev else 0.0)) / cap if cap > 0 else 0.0
        return await insert_ignore(s, LabMark, {"finding_id": f.id, "bar_ts": bar_ts, "pnl": pnl, "capital": cap,
                                                "ret": float(ret), "created_at": now}, ["finding_id", "bar_ts"])

    async def judge(self, s: AsyncSession, f: LabFinding, bar_ts: float, now: float, age: int = 0) -> str | None:
        """Demote on bad live evidence; otherwise ramp up when it has earned it. Returns why it was demoted (or, for
        a pairs finding whose hedge ratios have gone stale, retired)."""
        if f.tool in LS_TOOLS:
            ended = await self.judge_pairs(s, f, bar_ts, now, age)
            if ended:
                return ended
        rets = np.array([m.ret for m in (await s.execute(select(LabMark).where(LabMark.finding_id == f.id)
                                                           .order_by(LabMark.bar_ts))).scalars()], dtype=float)
        why = None
        if f.bad_reruns >= BAD_RERUNS:
            why = f"{f.bad_reruns} scheduled re-runs in a row judged over- or underfit"
        elif len(rets) >= DEMOTE_AFTER and gate.t_stat(rets) <= DEMOTE_T:
            why = f"live results below zero (t {gate.t_stat(rets):.2f} after {len(rets)} bars)"
        elif len(rets):
            worst = f.wf_max_drawdown or DEFAULT_WF_DD
            curve = 1.0 + np.cumsum(rets)
            dd = float(np.max(np.maximum.accumulate(np.maximum(curve, 1.0)) - curve))
            if dd > DEMOTE_DD_MULT * worst:
                why = f"live drawdown {dd:.1%} over twice the walk-forward's worst ({worst:.1%})"
        if why:
            f.state, f.reason, f.ended_at, f.ended_bar_ts, f.updated_at = "demoted", why, now, bar_ts, now
            return why
        mult = f.sleeve_mult
        for bars, step_to in ((RAMP_BARS[1], RAMP[2]), (RAMP_BARS[0], RAMP[1])):
            if len(rets) >= bars and gate.t_stat(rets[-bars:]) >= 0:
                mult = max(mult, step_to)
                break
        if mult != f.sleeve_mult:
            f.sleeve_mult, f.updated_at = mult, now
            f.reason = f"live results hold up: {mult:.0%} of its slot"
        return None

    async def pair_stops(self, s: AsyncSession, f: LabFinding) -> dict[str, int]:
        """How often each frozen pair was stopped (the rule's own stop or the ledger's pair stop), counted on its
        first leg's filled closing orders."""
        out: dict[str, int] = {}
        for pd in f.pairs or []:
            rows = (await s.execute(select(PaperOrder).join(PaperFill, PaperFill.order_id == PaperOrder.id)
                                    .join(LabFill, LabFill.fill_id == PaperFill.id)
                                    .where(LabFill.finding_id == f.id, PaperOrder.symbol == pd["a"],
                                           PaperOrder.reduce_only.is_(True)))).scalars()
            out[pair_name(pd)] = sum(1 for o in rows if (o.conditions or {}).get("stop"))
        return out

    async def judge_pairs(self, s: AsyncSession, f: LabFinding, bar_ts: float, now: float, age: int) -> str | None:
        why, state = None, "demoted"
        if age >= PAIR_MAX_AGE_BARS:
            why, state = (f"retired after {PAIR_MAX_AGE_BARS} bars: hedge ratios go stale, and the Lab may find "
                          "fresh pairs for the same symbols"), "retired"
        else:
            stops = await self.pair_stops(s, f)
            dropped = sorted(k for k, n in stops.items() if n >= PAIR_MAX_STOPS)
            live = dict(f.live or {})
            if dropped != live.get("dropped", []):
                live["dropped"] = dropped
                f.live = live
            if f.pairs and len(dropped) >= len(f.pairs):
                why = "every pair's relationship broke (each was stopped twice)"
        if why:
            f.state, f.reason, f.ended_at, f.ended_bar_ts, f.updated_at = state, why, now, bar_ts, now
        return why

    async def pair_orders(self, fid: int, market: str, d: Data) -> list[str]:
        """Orders for a pairs finding at the last closed bar: open flat pairs the replay holds, close held pairs
        it no longer holds. Both legs are written in the same commit with the same expiry."""
        book_id = lab_book_id(market)
        written: list[str] = []
        syms = d.setup.symbols
        logp = np.log(d.closes)
        n = len(d.ts)
        bar_ts = float(d.ts[-1])
        async with self.sf() as s:
            now = self.clock()
            f = await s.get(LabFinding, fid)
            if f is None or f.state != "active" or not f.pairs or await s.get(Book, book_id) is None:
                return written
            cap = await self.capital(s, f, now)
            if cap <= 0:
                return written
            entry_z, exit_z = float(f.params["entry_z"]), float(f.params["exit_z"])
            a = max(int(np.searchsorted(d.ts, f.t0, side="right")) - 1, 0)
            per = cap / len(f.pairs)
            dropped = set((f.live or {}).get("dropped") or [])
            min_order = self.limits.min_order(market)
            legs_left = MAX_BUYS_PER_HOUR - int(await s.scalar(select(func.count(PaperOrder.id)).where(
                PaperOrder.created_by == "lab", PaperOrder.reduce_only.is_(False),
                PaperOrder.created_at >= now - 3600)) or 0)
            expires = now + (US_ENTRY_LIFE if market == "us" else bars_to_seconds(market, 1))
            waiting: str | None = None
            for pd in f.pairs:
                pair = ls.thaw_pair(pd, syms)
                if pair is None:
                    continue
                path, z = ls.pair_positions(logp, pair, a, n, entry_z, exit_z)
                want, zt = int(path[-1]), float(z[-1])
                legs = {pd["a"]: await self.holding(s, book_id, pd["a"]), pd["b"]: await self.holding(s, book_id, pd["b"])}
                mine = {sym: h for sym, h in legs.items() if h.owner == fid and abs(h.qty) > DUST}
                cond = {"finding": fid, "tool": f.tool, "bar_ts": bar_ts, "pair": pair_name(pd), "z": round(zt, 3)}
                if mine:
                    held_a = legs[pd["a"]].qty if pd["a"] in mine else -legs[pd["b"]].qty
                    if want == (1 if held_a > 0 else -1):
                        continue  # still holding the pair: no top-ups
                    stop = abs(zt) > ls.STOP_Z
                    for sym, h in mine.items():
                        if await self.busy(s, book_id, sym, fid, now):
                            continue
                        side = "sell" if h.qty > 0 else "cover"
                        key = order_key(fid, bar_ts, sym, side)
                        if await insert_ignore(s, PaperOrder, {
                            "idempotency_key": key, "book_id": book_id, "symbol": sym,
                            "side": "sell" if h.qty > 0 else "buy", "purpose": "lab_exit", "notional": None,
                            "qty": abs(h.qty), "reduce_only": True, "status": "pending", "created_by": "lab",
                            "created_at": now, "expires_at": expires, "attempts": 0,
                            "conditions": {**cond, "stop": stop}}, ["idempotency_key"]):
                            written.append(key)
                    continue
                if want == 0 or pair_name(pd) in dropped or not (entry_z <= abs(zt) <= ls.STOP_Z):
                    continue
                if any(h.owner is not None and h.owner != fid and abs(h.qty) > DUST for h in legs.values()):
                    continue
                if any([await self.busy(s, book_id, sym, fid, now) for sym in legs]) or legs_left < 2:
                    continue
                long_sym, short_sym = (pd["a"], pd["b"]) if want == 1 else (pd["b"], pd["a"])
                w_a, w_b = 1.0 / (1.0 + pair.beta), pair.beta / (1.0 + pair.beta)
                money = {long_sym: per * (w_a if want == 1 else w_b), short_sym: per * (w_b if want == 1 else w_a)}
                if min(money.values()) < min_order:
                    waiting = (f"each leg would be about {min(money.values()):,.2f}, below the {min_order:,.2f} "
                               "minimum order: this finding cannot start trading at this account size")
                    continue
                for sym, side in ((long_sym, "buy"), (short_sym, "short")):
                    key = order_key(fid, bar_ts, sym, side)
                    if await insert_ignore(s, PaperOrder, {
                        "idempotency_key": key, "book_id": book_id, "symbol": sym,
                        "side": "buy" if side == "buy" else "sell",
                        "purpose": "lab_entry" if side == "buy" else "entry_short", "notional": money[sym],
                        "qty": None, "reduce_only": False, "status": "pending", "created_by": "lab",
                        "created_at": now, "expires_at": expires, "attempts": 0,
                        "conditions": {**cond, "hedge_ratio": round(pair.beta, 6), "leg": side}}, ["idempotency_key"]):
                        written.append(key)
                legs_left -= 2
            live = dict(f.live or {})
            if waiting and not written:
                live["waiting"] = waiting
            else:
                live.pop("waiting", None)
            if live != (f.live or {}):
                f.live = live
            await s.commit()
        return written

    # ------------------------------------------------------------------ orders
    async def write_orders(self, fid: int, market: str, bar_ts: float, weights: dict[str, float],
                           closes: dict[str, float]) -> list[str]:
        book_id = lab_book_id(market)
        written: list[str] = []
        async with self.sf() as s:
            now = self.clock()
            f = await s.get(LabFinding, fid)
            if f is None or f.state != "active" or await s.get(Book, book_id) is None:
                return written  # the ledger funds the lab book first
            cap = await self.capital(s, f, now)
            if cap <= 0:
                return written
            buys_left = MAX_BUYS_PER_HOUR - int(await s.scalar(select(func.count(PaperOrder.id)).where(
                PaperOrder.created_by == "lab", PaperOrder.side == "buy", PaperOrder.created_at >= now - 3600)) or 0)
            min_order = self.limits.min_order(market)
            plan: list[tuple[str, str, float]] = []  # (side, symbol, notional or qty)
            too_small: list[float] = []
            for sym, w in weights.items():
                px = closes.get(sym)
                h = await self.holding(s, book_id, sym)
                if not px or (h.owner is not None and h.owner != fid) or await self.busy(s, book_id, sym, fid, now):
                    continue
                current = h.qty * px if h.owner == fid else 0.0
                delta = w * cap - current
                if w <= 0 and h.owner == fid and h.qty > DUST:
                    plan.append(("sell", sym, h.qty))
                elif abs(delta) < max(MIN_CHANGE * cap, min_order):
                    if 0 < delta and delta >= MIN_CHANGE * cap and h.qty <= DUST:
                        too_small.append(delta)  # wanted, but below the market's minimum order
                    continue
                elif delta < 0 and h.owner == fid:
                    plan.append(("sell", sym, min(-delta / px, h.qty)))
                elif delta > 0:
                    plan.append(("buy", sym, delta))
            plan.sort(key=lambda p: p[0] != "sell")  # sells first: they free cash
            expires = now + (US_ENTRY_LIFE if market == "us" else bars_to_seconds(market, 1))
            live = dict(f.live or {})
            if too_small and not plan:
                live["waiting"] = (f"each order would be about {max(too_small):,.2f}, below the {min_order:,.2f} "
                                   "minimum order: this finding cannot start trading at this account size")
            else:
                live.pop("waiting", None)
            if live != (f.live or {}):
                f.live = live
            for side, sym, size in plan:
                if side == "buy":
                    if buys_left <= 0:
                        continue
                    buys_left -= 1
                key = order_key(fid, bar_ts, sym, side)
                row: dict[str, Any] = {
                    "idempotency_key": key, "book_id": book_id, "symbol": sym, "side": side,
                    "purpose": "lab_entry" if side == "buy" else "lab_exit",
                    "notional": size if side == "buy" else None, "qty": None if side == "buy" else size,
                    "reduce_only": side == "sell", "status": "pending", "created_by": "lab", "created_at": now,
                    "expires_at": expires, "attempts": 0,
                    "conditions": {"finding": fid, "tool": f.tool, "bar_ts": bar_ts, "weight": round(weights[sym], 6)},
                }
                if await insert_ignore(s, PaperOrder, row, ["idempotency_key"]):
                    written.append(key)
            await s.commit()
        return written

    async def holding(self, s: AsyncSession, book_id: str, symbol: str) -> Holding:
        bp = await s.get(BookPosition, (book_id, symbol))
        pos = await s.get(LabPosition, (book_id, symbol))
        qty = bp.qty if bp is not None and abs(bp.qty) > DUST else 0.0
        return Holding(qty, pos.finding_id if pos is not None else None)

    async def busy(self, s: AsyncSession, book_id: str, symbol: str, fid: int, now: float) -> bool:
        """An order for this symbol is still open, or this finding's entry was refused recently."""
        if (await s.execute(select(PaperOrder.id).where(PaperOrder.book_id == book_id, PaperOrder.symbol == symbol,
                                                        PaperOrder.status.in_(OPEN)).limit(1))).first():
            return True
        refused = (await s.execute(select(PaperOrder.id).where(
            PaperOrder.book_id == book_id, PaperOrder.symbol == symbol, PaperOrder.purpose == "lab_entry",
            PaperOrder.idempotency_key.like(f"lab:{fid}:%"), PaperOrder.status == "rejected",
            PaperOrder.created_at >= now - REJECT_PAUSE_DAYS * 86400).limit(1))).first()
        return refused is not None


def pair_name(pd: dict[str, Any]) -> str:
    return f"{pd['a']}|{pd['b']}"

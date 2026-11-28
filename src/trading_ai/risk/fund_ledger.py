"""The ledger's side of the fund layer (fund/): the sleeve split and the drawdown brake, per market.

Called only by LedgerService, which owns every balance, so a split move is decided and applied in one
transaction against current balances (no pending request can go stale).

* split: once a day, the trading sleeve's (trading + lab) share of the market's money is compared with its
  target (fund/policy.py). Outside the band, free cash moves one bounded step toward the target, at most once a
  week per market (idempotency key). Nothing is sold to rebalance; a gap free cash cannot close is recorded.
* brake: every hour the market's drawdown from its flow-adjusted peak picks a risk multiplier <= 1 that the
  ledger applies to new trading and Lab entries. It only ever lowers risk: it never touches exits, investing
  purchases, halts or the kill switch, and it recovers one step at a time.

Every change is a Decision row (book_id "fund:<market>") with a plain-English reason the dashboard shows.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.db import insert_ignore
from trading_ai.core.models import Book, BookSnapshot, CashMovement, Decision, FundState, PaperOrder
from trading_ai.core.ops import KILL_SWITCH, TRADING_PAUSED, flag_active
from trading_ai.fund import metrics, policy
from trading_ai.fund.config import FundConfigModel
from trading_ai.markets.catalog import CATALOG
from trading_ai.modes.lab_sleeve import MAX_LAB_LOSS_PCT, lab_book_id
from trading_ai.modes.requests import fund_config

if TYPE_CHECKING:
    from trading_ai.risk.ledger_service import LedgerService

MARKETS = ("crypto", "us", "in")
BRAKE_EVERY_S = 3600.0
REBALANCE_EVERY_S = 86400.0
RETRY_S = 3600.0
LAB_GUARD = 0.5  # no money into trading while the Lab has lost half its cap
IN_FLIGHT = ("queued", "running", "decided")
CUR = {"USD": "$", "INR": "₹"}


def money(amount: float, currency: str) -> str:
    return f"{CUR.get(currency, currency + ' ')}{amount:,.2f}"


def iso_week(ts: float) -> str:
    y, w, _ = dt.datetime.fromtimestamp(ts, dt.UTC).isocalendar()
    return f"{y}-W{w:02d}"


async def risk_mult(s: AsyncSession, market: str) -> float:
    """The brake's multiplier on new trading and Lab entries in `market` (1.0 when never set)."""
    fs = await s.get(FundState, market)
    return min(1.0, max(0.0, fs.risk_mult)) if fs is not None else 1.0


class FundLedger:
    def __init__(self, svc: LedgerService) -> None:
        self.svc = svc

    async def _lock(self, s: AsyncSession, market: str) -> None:
        if s.get_bind().dialect.name == "postgresql":  # every book of the market, in a fixed order
            ids = sorted((f"investing:{market}", f"trading:{market}", lab_book_id(market)))
            await s.execute(select(Book.id).where(Book.id.in_(ids)).order_by(Book.id).with_for_update())

    async def step(self) -> int:
        n = 0
        for market in MARKETS:
            async with self.svc.sf() as s:
                now = self.svc.now()
                inv = await s.get(Book, f"investing:{market}")
                trd = await s.get(Book, f"trading:{market}")
                if inv is None and trd is None:
                    continue
                fs = await s.get(FundState, market)
                due_brake = fs is None or now - (fs.last_brake_at or 0.0) >= BRAKE_EVERY_S
                due_split = fs is None or now - (fs.last_eval_at or 0.0) >= REBALANCE_EVERY_S
                if not (due_brake or due_split):
                    continue
                await self._lock(s, market)
                lab = await s.get(Book, lab_book_id(market))
                books = [b for b in (inv, trd, lab) if b is not None]
                states = {b.id: await self.svc.book_state(s, b, now) for b in books}
                nav = sum(st["equity"] for st in states.values())
                contributed = sum(b.net_contributed for b in books)
                stale = any(st["stale"] > 0 for st in states.values())
                if fs is None:
                    fs = FundState(market=market, risk_mult=1.0, brake_level=0, peak_nav=nav,
                                   last_net_contributed=contributed, updated_at=now)
                    s.add(fs)
                cfg = await fund_config(s, market)
                cur = CATALOG[market].currency
                if due_brake:
                    n += await self._brake(s, market, fs, cfg, nav, contributed, stale, cur, now)
                if due_split:
                    n += await self._split(s, market, fs, cfg, inv, trd, lab, states, stale, cur, now)
                fs.updated_at = now
                await s.commit()
        return n

    # ------------------------------------------------------------------ brake
    async def _brake(self, s: AsyncSession, market: str, fs: FundState, cfg: FundConfigModel, nav: float,
                     contributed: float, stale: bool, cur: str, now: float) -> int:
        fs.last_brake_at = now
        if cfg.brake == "off":
            if fs.brake_level == 0 and fs.risk_mult >= 1.0:
                return 0
            old = fs.risk_mult
            fs.brake_level, fs.risk_mult, fs.brake_changed_at = 0, 1.0, now
            return await self._decide(s, market, "fund_brake", f"fund:brake:{market}:{int(now)}", "executed",
                                      "brake", {"from_mult": old, "to_mult": 1.0, "level": 0, "by": "owner"},
                                      "The drawdown brake is switched off in your fund settings, so new trades "
                                      "are back to full size.", now)
        if stale:  # never re-rate on old prices
            return 0
        fs.peak_nav += contributed - fs.last_net_contributed  # money in or out is not a gain or a loss
        fs.last_net_contributed = contributed
        fs.peak_nav = max(fs.peak_nav, nav)
        dd = 1 - nav / fs.peak_nav if fs.peak_nav > 0 else 0.0
        level = policy.next_level(dd, fs.brake_level, now - (fs.brake_changed_at or 0.0))
        if level == fs.brake_level:
            return 0
        old, new = fs.risk_mult, policy.brake_mult(level)
        fs.brake_level, fs.risk_mult, fs.brake_changed_at = level, new, now
        name = CATALOG[market].label
        if new < old:
            why = (f"The {name} money is {dd:.1%} below its high of {money(fs.peak_nav, cur)}, so new trades are "
                   f"cut to {new:.0%} of their normal size until it recovers. Selling is never limited.")
        else:
            why = (f"The {name} money has recovered to {dd:.1%} below its high, so new trades go back up to "
                   f"{new:.0%} of their normal size.")
        plan = {"drawdown": dd, "peak_nav": fs.peak_nav, "nav": nav, "from_mult": old, "to_mult": new,
                "level": level, "by": "auto"}
        return await self._decide(s, market, "fund_brake", f"fund:brake:{market}:{int(now)}", "executed", "brake",
                                  plan, why, now)

    # ------------------------------------------------------------------ split
    async def _split(self, s: AsyncSession, market: str, fs: FundState, cfg: FundConfigModel, inv: Book | None,
                     trd: Book | None, lab: Book | None, states: dict[str, dict[str, Any]], stale: bool, cur: str,
                     now: float) -> int:
        retry = now - REBALANCE_EVERY_S + RETRY_S
        if cfg.mode == "off" or inv is None or trd is None:
            fs.last_eval_at = now
            return 0
        if (stale or any(b.status != "active" or b.halted_reason for b in (inv, trd))
                or await flag_active(s, KILL_SWITCH) or await flag_active(s, TRADING_PAUSED)
                or await self._busy(s, (inv.id, trd.id))):
            fs.last_eval_at = retry  # look again in an hour
            return 0
        inv_eq = states[inv.id]["equity"]
        lab_eq = states[lab.id]["equity"] if lab is not None else 0.0
        trd_eq = states[trd.id]["equity"] + lab_eq
        nav = inv_eq + trd_eq
        if nav <= 0 or inv_eq <= 0 or trd_eq <= 0:  # not funded yet: the starting split is not known
            fs.last_eval_at = retry
            return 0
        fs.last_eval_at = now
        if fs.prior_trading_weight is None:
            fs.prior_trading_weight = trd_eq / nav  # the owner's setup split
        prior = fs.prior_trading_weight
        periods = metrics.ANNUAL_DAYS[market]
        r_inv = await self._returns(s, [inv.id], now)
        r_trd = await self._returns(s, [trd.id] + ([lab.id] if lab else []), now)
        n_days = min(len(r_inv), len(r_trd))
        s_inv = metrics.sharpe(r_inv, periods, policy.MIN_DAYS)
        s_trd = metrics.sharpe(r_trd, periods, policy.MIN_DAYS)
        target = policy.target_weight(prior, s_trd, s_inv, n_days, cfg)
        icfg = await self.svc.active_config(s, inv.id) or {}
        free_inv = (states[inv.id]["buying_power"] - await self._pending_buys(s, inv.id)
                    - float(icfg.get("cash_reserve_pct", 0.05)) * states[inv.id]["equity"])
        lab_need = 0.0
        if lab is not None:
            lab_need = max(0.0, (await self.svc.lab.sleeve(s, market, now)).target - lab_eq)
        free_trd = (states[trd.id]["buying_power"] - await self._pending_buys(s, trd.id)
                    - cfg.trading_cash_floor_pct * states[trd.id]["equity"] - lab_need)
        shift = policy.plan_shift(nav, trd_eq, target, free_inv, free_trd, cfg)
        if shift is None:
            return 0
        current = trd_eq / nav
        week = iso_week(now)
        plan = {"mode": cfg.mode, "prior": prior, "target": target, "current": current,
                "sharpe": {"investing": s_inv, "trading": s_trd, "n_days": n_days, "shrink": policy.shrink(n_days)},
                "drift": current - target, "free_cash": {"investing": free_inv, "trading": free_trd},
                "amount": shift.amount, "src": f"{shift.src}:{market}", "dst": f"{shift.dst}:{market}",
                "capped_by": shift.capped_by, "nav": nav, "currency": cur}
        because = self._because(cfg, prior, target, s_trd, s_inv, n_days)
        if shift.dst == "trading" and lab is not None and (
                lab.halted_reason or lab.net_contributed - lab_eq >= LAB_GUARD * MAX_LAB_LOSS_PCT * trd_eq):
            why = (f"Trading is at {current:.0%} of the money and its target is {target:.0%}, but no money is "
                   f"added while the Lab is close to its loss limit.")
            return await self._decide(s, market, "fund_rebalance", f"fund:rebalance:{market}:{week}:held",
                                      "skipped", "hold", plan, why, now)
        if shift.amount <= 0:
            side = "Investing" if shift.src == "investing" else "Trading"
            why = (f"Trading is at {current:.0%} of the money and its target is {target:.0%} ({because}), but "
                   f"{side} has no spare cash to move without selling, and the fund never sells to rebalance.")
            return await self._decide(s, market, "fund_rebalance", f"fund:rebalance:{market}:{week}:held",
                                      "skipped", "hold", plan, why, now)
        books = {"investing": inv, "trading": trd}
        src, dst = books[shift.src], books[shift.dst]
        tid = await self._move(s, src, dst, shift.amount, f"fund:{market}:{week}", now, because)
        if tid is None:
            return 0  # this week's move is done
        plan["transfer_id"] = tid
        cap = {"gap": "", "max_shift": f" (at most {cfg.max_shift_pct:.0%} of the money moves per week)",
               "free_cash": " (all the spare cash there was)"}[shift.capped_by]
        why = (f"Moved {money(shift.amount, cur)} from {shift.src.title()} to {shift.dst.title()}{cap}: trading "
               f"was {current:.0%} of the money and its target is {target:.0%} because {because}.")
        return await self._decide(s, market, "fund_rebalance", f"fund:rebalance:{market}:{week}", "executed",
                                  "transfer", plan, why, now)

    @staticmethod
    def _because(cfg: FundConfigModel, prior: float, target: float, s_trd: float | None, s_inv: float | None,
                 n_days: int) -> str:
        if cfg.mode == "custom":
            return f"you chose {target:.0%} in your fund settings"
        if n_days < policy.MIN_DAYS or s_trd is None or s_inv is None:
            return (f"it keeps your starting split of {prior:.0%} until there are {policy.MIN_DAYS} days of "
                    f"results (there are {n_days})")
        better = "trading" if s_trd > s_inv else "investing"
        return (f"over {n_days} days {better} earned more for the risk it took (Sharpe {s_trd:.2f} for trading, "
                f"{s_inv:.2f} for investing), weighed against your starting split of {prior:.0%}")

    async def _busy(self, s: AsyncSession, book_ids: tuple[str, ...]) -> bool:
        """A purchase or trade is being decided for one of the books: its cash is spoken for."""
        return (await s.execute(select(Decision.id).where(Decision.book_id.in_(book_ids),
                                                          Decision.status.in_(IN_FLIGHT)).limit(1))).first() is not None

    async def _pending_buys(self, s: AsyncSession, book_id: str) -> float:
        v = await s.scalar(select(func.coalesce(func.sum(PaperOrder.notional), 0.0)).where(
            PaperOrder.book_id == book_id, PaperOrder.side == "buy", PaperOrder.reduce_only.is_(False),
            PaperOrder.status.in_(("pending", "claimed"))))
        return float(v or 0.0)

    async def _returns(self, s: AsyncSession, book_ids: list[str], now: float) -> list[float]:
        rows = (await s.execute(select(BookSnapshot.book_id, BookSnapshot.ts, BookSnapshot.equity,
                                       BookSnapshot.net_contributed).where(
            BookSnapshot.book_id.in_(book_ids), BookSnapshot.ts >= now - 400 * metrics.DAY))).all()
        per: dict[str, list[tuple[float, float, float]]] = {b: [] for b in book_ids}
        for bid, ts, eq, c in rows:
            per[bid].append((ts, eq, c))
        return metrics.returns(metrics.combine([metrics.daily_points(per[b]) for b in book_ids]))

    async def _move(self, s: AsyncSession, src: Book, dst: Book, amount: float, key: str, now: float,
                    reason: str) -> str | None:
        """A same-currency transfer applied in this transaction (accounting as LedgerService._apply_transfer).
        None if `key` was already used."""
        await s.flush()
        tid = f"fund-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:16]}"
        common = {"transfer_id": tid, "status": "applied", "requested_by": "fund", "requested_at": now,
                  "applied_at": now, "reason": reason[:300]}
        if not await insert_ignore(s, CashMovement, {"idempotency_key": f"{key}:out", "book_id": src.id,
                                                     "kind": "transfer_out", "amount": -amount, **common},
                                   ["idempotency_key"]):
            return None
        await insert_ignore(s, CashMovement, {"idempotency_key": f"{key}:in", "book_id": dst.id,
                                              "kind": "transfer_in", "amount": amount, **common}, ["idempotency_key"])
        src.cash -= amount
        src.net_contributed -= amount
        src.peak_equity -= amount
        dst.cash += amount
        dst.net_contributed += amount
        dst.peak_equity += amount
        src.updated_at = dst.updated_at = now
        return tid

    async def _decide(self, s: AsyncSession, market: str, kind: str, key: str, status: str, action: str,
                      plan: dict[str, Any], why: str, now: float) -> int:
        ok = await insert_ignore(s, Decision, {
            "event_key": key, "book_id": f"fund:{market}", "kind": kind, "trigger": {"source": "fund"},
            "status": status, "action": action, "plan": plan, "final": {"reason_text": why},
            "cost_usd": 0.0, "created_at": now, "decided_at": now}, ["event_key"])
        return int(bool(ok))

"""Dashboard routes for the owner's monthly goal: set it, see how each month went, and how realistic it is.

The goal is a yardstick, never a trading input. Nothing that sizes, gates or approves a trade reads `user_goal`
(tests/test_safety.py), so a goal cannot make the app take more risk. "Trying to reach it" means: showing progress,
the return it needs on the money in the books, and what it would take, next to what the paper books have earned.
Met months and raises are derived on read from the stored equity history, so nothing changes at month end and an
update has nothing to reset.
"""

from __future__ import annotations

import calendar
import math
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Book, BookSnapshot, UserGoal
from trading_ai.core.timeutil import now_ts

MAX_ITEMS = 20
HISTORY_MONTHS = 24
MIN_DAYS = 30            # a track record shorter than this is "too early to tell"
REALISTIC_CEILING = 0.01  # a goal needing more than 1% a month is never called realistic, whatever the record
STRETCH_CEILING = 0.03    # nor more than 3% a month a stretch: one lucky month must not bless a 5%-a-month goal


class GoalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=60)
    amount: float = Field(gt=0, le=10_000_000)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("name is empty")
        return v


class GoalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: Literal["USD", "INR"] = "USD"
    items: list[GoalItem] = Field(default_factory=list, max_length=MAX_ITEMS)
    monthly: float | None = Field(default=None, gt=0, le=10_000_000)  # one amount when there are no items
    raise_on: bool = False
    raise_pct: float = Field(default=10, ge=1, le=100)

    def base(self) -> float:
        return round(sum(i.amount for i in self.items), 2) if self.items else round(self.monthly or 0.0, 2)


# ---------------------------------------------------------------------- months (UTC)
def month_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m")


def month_bounds(key: str) -> tuple[float, float]:
    y, m = int(key[:4]), int(key[5:7])
    start = datetime(y, m, 1, tzinfo=UTC).timestamp()
    return start, start + calendar.monthrange(y, m)[1] * 86400


def next_month(key: str) -> str:
    y, m = int(key[:4]), int(key[5:7])
    return f"{y + (m == 12):04d}-{(m % 12) + 1:02d}"


def months_from(first: str, last: str) -> list[str]:
    out, k = [], first
    while k <= last:
        out.append(k)
        k = next_month(k)
    return out


def chain_targets(base: float, raise_on: bool, step: float, made: list[float | None]) -> list[float]:
    """Target for each month in order. The month the goal is set never triggers a raise (index 0); after a later
    month that meets its target the next one climbs by `step` (when on). Never below the base."""
    targets: list[float] = []
    t = base
    for i, m in enumerate(made):
        t = round(max(t, base), 2)  # cents: 100 * 1.1 must meet a month that made exactly 110
        targets.append(t)
        if 0 < i < len(made) - 1 and raise_on and m is not None and m >= t:
            t = t * (1 + step)
    return targets


def verdict(need: float | None, got: float | None, days: float) -> str:
    """need, got: fractions per month. One function, constants above."""
    if need is None:
        return "no_capital"
    if got is None or days < MIN_DAYS:
        return "too_early"
    if got <= 0:
        return "not_realistic_now"
    if need <= got and need <= REALISTIC_CEILING:
        return "realistic"
    if need <= 2 * got and need <= STRETCH_CEILING:
        return "stretch"
    return "not_realistic"


def feasibility(target: float, capital: float | None, got: float | None, days: float,
                trading_capital: float | None = None) -> dict[str, Any]:
    need = target / capital if capital and capital > 0 else None
    return {
        "capital": capital, "need_monthly": need, "need_yearly": need * 12 if need is not None else None,
        "got_monthly": got, "days": days, "verdict": verdict(need, got, days),
        "capital_needed": target / got if got and got > 0 and days >= MIN_DAYS else None,
        "trading_capital": trading_capital,
        "need_monthly_trading": target / trading_capital if trading_capital else None,
        "ceilings": {"realistic": REALISTIC_CEILING, "stretch": STRETCH_CEILING, "min_days": MIN_DAYS},
    }


def _convert(amount: float, cur: str, to: str, fx: dict[str, Any] | None) -> float | None:
    if cur == to:
        return amount
    if fx is None:
        return None
    return amount * fx["rate"] if (cur, to) == ("USD", "INR") else amount / fx["rate"]


def _goal_json(g: UserGoal) -> dict[str, Any]:
    return {"currency": g.currency, "items": g.items or [], "monthly": g.monthly, "raise_on": g.raise_on,
            "raise_pct": round(g.raise_step * 100, 2), "since": g.since, "updated_at": g.updated_at}


async def _change(s: Any, books: list[Book], views: dict[str, dict[str, Any]] | None, start: float, end: float,
                  cur: str, fx: dict[str, Any] | None) -> dict[str, Any] | None:
    """Money made across the books between two times, after removing money added or taken out; split into what was
    locked in by selling and what is still open. `views` (live values, as on Home) end the current month; past months
    end at their last snapshot. A book opened during the period starts from nothing made. Books without an exchange
    rate are left out (and listed)."""
    total = realized = 0.0
    seen, left_out = False, []
    for b in books:
        if b.created_at >= end:
            continue
        base = select(BookSnapshot).where(BookSnapshot.book_id == b.id)
        a_profit = a_real = 0.0
        if b.created_at < start:
            a = (await s.execute(base.where(BookSnapshot.ts < start).order_by(BookSnapshot.ts.desc()).limit(1))).scalars().first()
            if a is None:
                a = (await s.execute(base.where(BookSnapshot.ts >= start).order_by(BookSnapshot.ts).limit(1))).scalars().first()
            if a is not None:
                a_profit, a_real = a.equity - a.net_contributed, a.realized_pnl
        if views is not None:
            v = views[b.id]
            z_profit, z_real = v["equity"] - v["net_contributed"], v["realized"]
        else:
            z = (await s.execute(base.where(BookSnapshot.ts < end).order_by(BookSnapshot.ts.desc()).limit(1))).scalars().first()
            if z is None:
                continue
            z_profit, z_real = z.equity - z.net_contributed, z.realized_pnl
        p = _convert(z_profit - a_profit, b.currency, cur, fx)
        rp = _convert(z_real - a_real, b.currency, cur, fx)
        if p is None or rp is None:
            left_out.append(b.id)
            continue
        total, realized, seen = total + p, realized + rp, True
    if not seen:
        return None
    return {"made": round(total, 2), "locked_in": round(realized, 2), "open": round(total - realized, 2),
            "left_out": left_out}


async def goal_state(s: Any, ctx: Any, now: float) -> dict[str, Any]:
    from trading_ai.api.v2 import _fx, book_view

    g = await s.get(UserGoal, 1)
    if g is None:
        return {"goal": None, "paper": True}
    fx = await _fx(s)
    books = list((await s.execute(select(Book).order_by(Book.id))).scalars())
    views = {b.id: await book_view(s, ctx, b, now) for b in books}  # the same live values Home shows
    cur = g.currency
    this = month_key(now)
    months = months_from(g.since, this)[-60:]  # the chain starts at the goal's first month (raises carry over)
    changes = []
    for k in months:
        start, end = month_bounds(k)
        changes.append(await _change(s, books, views if end > now else None, start, min(end, now), cur, fx))
    made = [c["made"] if c else None for c in changes]
    targets = chain_targets(g.monthly, g.raise_on, g.raise_step, made)
    history = [{"month": k, "goal": t, "made": m, "met": (m is not None and m >= t)}
               for k, t, m in zip(months[:-1], targets[:-1], made[:-1], strict=True)]
    raised_from = None
    if len(targets) >= 2 and targets[-1] > targets[-2]:
        raised_from = {"amount": targets[-2], "month": months[-2]}
    # The basis is money put in (it does not move with prices); profit is what Home shows as "since you started".
    contributed = profit = trading = 0.0
    first_ts: float | None = None
    left_out: list[str] = []
    for b in books:
        v = views[b.id]
        nc, pr = _convert(v["net_contributed"], b.currency, cur, fx), _convert(v["pnl"], b.currency, cur, fx)
        if nc is None or pr is None:
            left_out.append(b.id)
            continue
        if nc <= 0:
            continue
        contributed, profit = contributed + nc, profit + pr
        if b.mode == "trading" and not b.id.startswith("lab:"):  # the Lab's sleeve is research, not a trading book
            trading += nc
        first_ts = b.created_at if first_ts is None else min(first_ts, b.created_at)
    days = max(0.0, (now - first_ts) / 86400) if first_ts else 0.0
    # simple monthly rate: profit / money put in / months running (the goal is a fixed monthly amount)
    got = profit / contributed / (days / 30.44) if contributed > 0 and days >= MIN_DAYS else None
    start, end = month_bounds(this)
    target, now_change = targets[-1], changes[-1]
    return {
        "goal": _goal_json(g), "paper": True,
        "month": {"key": this, "target": target, "raised_from": raised_from,
                  "made": now_change["made"] if now_change else None,
                  "locked_in": now_change["locked_in"] if now_change else None,
                  "open": now_change["open"] if now_change else None,
                  "left_out": now_change["left_out"] if now_change else [],
                  # whole UTC days after today
                  "days_left": max(0, int((end - now) // 86400)), "first_month": len(months) == 1},
        "history": list(reversed(history))[:HISTORY_MONTHS],
        "record": {"profit": round(profit, 2), "contributed": round(contributed, 2), "days": round(days, 1),
                   "left_out": left_out},
        "feasibility": feasibility(target, contributed or None, got, days, trading or None),
        "fx_missing": fx is None and any(b.currency != cur for b in books),
    }


def build_goal_router(sf: SessionFactory, ctx: Any) -> APIRouter:
    from trading_ai.api.v2 import guard_mutation

    r = APIRouter(prefix="/api/v2/goal")

    @r.get("")
    async def get_goal() -> dict[str, Any]:
        async with sf() as s:
            return _finite(await goal_state(s, ctx, now_ts()))

    @r.put("")
    async def put_goal(body: GoalBody, request: Request) -> dict[str, Any]:
        guard_mutation(request)
        base = body.base()
        if base <= 0:
            raise HTTPException(422, {"errors": ["Enter an amount above zero."]})
        now = now_ts()
        async with sf() as s:
            g = await s.get(UserGoal, 1)
            since = month_key(now)
            if g is not None and g.currency == body.currency and abs(g.monthly - base) < 0.005:
                since = g.since  # same amount: the record and its raises carry on; a new amount starts them again
            row = {"currency": body.currency, "items": [i.model_dump() for i in body.items],
                   "monthly": base, "raise_on": body.raise_on, "raise_step": body.raise_pct / 100, "since": since,
                   "updated_at": now}
            if g is None:
                s.add(UserGoal(id=1, **row))
            else:
                for k, v in row.items():
                    setattr(g, k, v)
            await s.commit()
            return _finite(await goal_state(s, ctx, now))

    @r.delete("")
    async def delete_goal(request: Request) -> dict[str, Any]:
        guard_mutation(request)
        async with sf() as s:
            g = await s.get(UserGoal, 1)
            if g is not None:
                await s.delete(g)
                await s.commit()
        return {"goal": None, "paper": True}

    return r


def _finite(x: Any) -> Any:
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_finite(v) for v in x]
    return x

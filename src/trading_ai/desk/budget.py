"""AI spend control shared by every process and retry.

Each model call *reserves* its worst-case cost before it is sent: input estimate at the input price,
`max_output_tokens` (reasoning included) at the output price, plus the expected web-search calls.
The reservation is checked against per-decision, daily and monthly caps inside one transaction that
first bumps a single lock row, so two workers cannot both squeeze under the same cap.
After the call it settles to the measured usage; a timed-out call stays charged at its estimate
(it may have been billed). Search calls are priced per call and count toward every cap.
"""

from __future__ import annotations

import calendar
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import case, func, select, update

from trading_ai.core.config import DeskConfig, ModelPrice
from trading_ai.core.db import SessionFactory, insert_ignore
from trading_ai.core.models import BudgetLock, LLMUsage
from trading_ai.core.timeutil import now_ts

CHARS_PER_TOKEN = 3.5


class BudgetExhausted(RuntimeError):
    def __init__(self, scope: str, used: float, cap: float) -> None:
        super().__init__(f"{scope} AI budget exhausted: {used:.4f} + reservation > {cap:.2f} USD")
        self.scope = scope


@dataclass(frozen=True)
class Reservation:
    key: str
    est_cost: float


def price_for(cfg: DeskConfig, model: str) -> ModelPrice:
    if model in cfg.prices:
        return cfg.prices[model]
    # Unknown model: charge as the most expensive configured model, never as free.
    return max(cfg.prices.values(), key=lambda p: p.output_per_m)


def estimate_cost(cfg: DeskConfig, model: str, prompt_chars: int, max_output_tokens: int, searches: int) -> float:
    p = price_for(cfg, model)
    tokens_in = prompt_chars / CHARS_PER_TOKEN
    return tokens_in * p.input_per_m / 1e6 + max_output_tokens * p.output_per_m / 1e6 + searches * cfg.web_search_per_call_usd


def actual_cost(cfg: DeskConfig, model: str, input_tokens: int, cached_tokens: int, output_tokens: int,
                searches: int) -> float:
    p = price_for(cfg, model)
    fresh = max(0, input_tokens - cached_tokens)
    return (fresh * p.input_per_m + cached_tokens * p.cached_input_per_m + output_tokens * p.output_per_m) / 1e6 \
        + searches * cfg.web_search_per_call_usd


def _day_month(ts: float) -> tuple[str, str]:
    t = time.gmtime(ts)
    return time.strftime("%Y-%m-%d", t), time.strftime("%Y-%m", t)


class Budget:
    def __init__(self, cfg: DeskConfig, sf: SessionFactory) -> None:
        self.cfg = cfg
        self.sf = sf

    async def reserve(self, key: str, *, decision_id: int | None, role: str, provider: str, model: str,
                      effort: str | None, est_cost: float, now: float | None = None) -> Reservation:
        now = now or now_ts()
        day, month = _day_month(now)
        async with self.sf() as s:
            await insert_ignore(s, BudgetLock, {"key": "llm", "n": 0}, ["key"])
            # Taking the write lock first serialises the check-then-insert across processes.
            await s.execute(update(BudgetLock).where(BudgetLock.key == "llm").values(n=BudgetLock.n + 1))
            existing = (await s.execute(select(LLMUsage).where(LLMUsage.reservation_key == key))).scalars().first()
            if existing is not None and existing.status == "reserved":
                await s.commit()
                return Reservation(key, existing.est_cost_usd)
            if existing is not None:
                # The same attempt is being replayed after its first run was settled/released (crash before the
                # step was stored). That replay spends again, so it gets its own key and a fresh cap check.
                n = (await s.execute(select(func.count(LLMUsage.id)).where(
                    LLMUsage.reservation_key.like(f"{key}#%")))).scalar() or 0
                key = f"{key}#{int(n) + 1}"

            def spent(col: Any, val: Any) -> Any:
                charged = func.coalesce(func.sum(
                    case((LLMUsage.status == "settled", LLMUsage.cost_usd),
                              (LLMUsage.status == "reserved", LLMUsage.est_cost_usd), else_=0.0)), 0.0)
                return select(charged).where(col == val)

            checks = [("monthly", spent(LLMUsage.month, month), self.cfg.monthly_usd),
                      ("daily", spent(LLMUsage.day, day), self.cfg.daily_usd)]
            if decision_id is not None:
                checks.append(("per-decision", spent(LLMUsage.decision_id, decision_id), self.cfg.per_decision_usd))
            for scope, q, cap in checks:
                used = float((await s.execute(q)).scalar() or 0.0)
                if used + est_cost > cap + 1e-12:
                    await s.rollback()
                    raise BudgetExhausted(scope, used, cap)
            s.add(LLMUsage(reservation_key=key, decision_id=decision_id, role=role, provider=provider, model=model,
                           effort=effort, status="reserved", est_cost_usd=est_cost, cost_usd=0.0,
                           day=day, month=month, ts=now))
            await s.commit()
        return Reservation(key, est_cost)

    async def settle(self, key: str, *, cost: float, prompt_tokens: int, completion_tokens: int,
                     search_calls: int) -> None:
        async with self.sf() as s:
            await s.execute(update(LLMUsage).where(LLMUsage.reservation_key == key).values(
                status="settled", cost_usd=cost, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                search_calls=search_calls))
            await s.commit()

    async def release(self, key: str) -> None:
        """The request certainly never reached the provider (e.g. missing key): free the hold."""
        async with self.sf() as s:
            await s.execute(update(LLMUsage).where(LLMUsage.reservation_key == key).values(status="released"))
            await s.commit()

    async def charge_estimate(self, key: str) -> None:
        """Outcome unknown (timeout, dropped connection): keep the worst case as the charge."""
        async with self.sf() as s:
            await s.execute(update(LLMUsage).where(LLMUsage.reservation_key == key).values(
                status="settled", cost_usd=LLMUsage.est_cost_usd))
            await s.commit()

    async def summary(self, now: float | None = None) -> dict[str, Any]:
        now = now or now_ts()
        day, month = _day_month(now)
        async with self.sf() as s:
            async def total(col: Any, val: Any) -> tuple[float, float, int, int]:
                row = (await s.execute(select(
                    func.coalesce(func.sum(LLMUsage.cost_usd), 0.0),
                    func.coalesce(func.sum(case((LLMUsage.status == "reserved", LLMUsage.est_cost_usd),
                                                     else_=0.0)), 0.0),
                    func.count(LLMUsage.id).filter(LLMUsage.status != "released"),
                    func.coalesce(func.sum(LLMUsage.search_calls), 0),
                ).where(col == val))).one()
                return float(row[0]), float(row[1]), int(row[2]), int(row[3])

            d, m = await total(LLMUsage.day, day), await total(LLMUsage.month, month)
        y, mo = map(int, month.split("-"))
        days_in_month = calendar.monthrange(y, mo)[1]
        return {
            "day": {"spent": d[0], "reserved": d[1], "calls": d[2], "searches": d[3], "cap": self.cfg.daily_usd},
            "month": {"spent": m[0], "reserved": m[1], "calls": m[2], "searches": m[3], "cap": self.cfg.monthly_usd,
                      "days_in_month": days_in_month},
            "per_decision_cap": self.cfg.per_decision_usd,
            "exhausted": d[0] + d[1] >= self.cfg.daily_usd or m[0] + m[1] >= self.cfg.monthly_usd,
            "prices": {k: v.model_dump() for k, v in self.cfg.prices.items()},
            "web_search_per_call": self.cfg.web_search_per_call_usd,
            "note": "estimated from token counts and published prices; check the xAI console for billed amounts",
        }

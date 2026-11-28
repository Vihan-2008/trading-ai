"""AI spend ledger: caps across workers, replay of the same reservation, settlement."""

from __future__ import annotations

import asyncio

import pytest

from trading_ai.core.config import DeskConfig
from trading_ai.desk.budget import Budget, BudgetExhausted


async def test_replayed_reservation_is_reused_not_double_counted(sf):
    """Regression: a worker that crashed after reserving re-reserves with the same key on replay.
    That raised AttributeError (wrong field name) and killed the job on every retry."""
    b = Budget(DeskConfig(daily_usd=1.0, monthly_usd=5.0, per_decision_usd=1.0), sf)
    r1 = await b.reserve("d1:lead:0:a0", decision_id=1, role="lead", provider="xai", model="grok-4.7",
                         effort="medium", est_cost=0.4)
    r2 = await b.reserve("d1:lead:0:a0", decision_id=1, role="lead", provider="xai", model="grok-4.7",
                         effort="medium", est_cost=0.4)
    assert r1 == r2
    s = await b.summary()
    assert s["day"]["reserved"] == pytest.approx(0.4) and s["day"]["calls"] == 1


async def test_concurrent_reservations_never_exceed_the_daily_cap(sf):
    b = Budget(DeskConfig(daily_usd=1.0, monthly_usd=5.0, per_decision_usd=10.0), sf)

    async def one(i: int) -> bool:
        try:
            await b.reserve(f"k{i}", decision_id=i, role="chart", provider="xai", model="grok-4.7",
                            effort="medium", est_cost=0.3)
            return True
        except BudgetExhausted:
            return False

    ok = await asyncio.gather(*(one(i) for i in range(10)))
    assert sum(ok) == 3  # 3 x 0.30 <= 1.00 < 4 x 0.30
    s = await b.summary()
    assert s["day"]["reserved"] <= 1.0 + 1e-9


async def test_settle_and_release(sf):
    b = Budget(DeskConfig(daily_usd=1.0), sf)
    await b.reserve("a", decision_id=None, role="news", provider="xai", model="grok-4.7", effort="low", est_cost=0.5)
    await b.settle("a", cost=0.01, prompt_tokens=100, completion_tokens=50, search_calls=1)
    await b.reserve("b", decision_id=None, role="news", provider="xai", model="grok-4.7", effort="low", est_cost=0.5)
    await b.release("b")
    s = await b.summary()
    assert s["day"]["spent"] == pytest.approx(0.01) and s["day"]["reserved"] == 0 and s["day"]["searches"] == 1

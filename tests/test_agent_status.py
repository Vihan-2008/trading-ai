"""Per-bot status: the helper's bookkeeping and that every bot shows on the dashboard API."""

from __future__ import annotations

from sqlalchemy import select

from tests.test_api import _client
from tests.test_integration import seed_market
from trading_ai.agents.base import AgentContext
from trading_ai.api.app import create_app
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import AgentStatus
from trading_ai.core.ops import set_agent_status
from trading_ai.llm.grok import GrokClient
from trading_ai.orchestrator.service import ALL_AGENTS, Orchestrator
from trading_ai.risk.limits import RiskLimits


async def _row(sf: SessionFactory, name: str) -> AgentStatus:
    async with sf() as s:
        row = (
            await s.execute(select(AgentStatus).where(AgentStatus.agent == name))
        ).scalar_one()
        return row


async def test_status_bookkeeping(sf: SessionFactory) -> None:
    await set_agent_status(sf, "ops", "Starting")
    assert (await _row(sf, "ops")).error_count == 0

    await set_agent_status(sf, "ops", "Idle", ok=True)
    first = await _row(sf, "ops")
    assert first.status == "Idle" and first.last_success is not None

    await set_agent_status(sf, "ops", "Error", error="boom")
    await set_agent_status(sf, "ops", "Error", error="boom again")
    failing = await _row(sf, "ops")
    assert failing.error_count == 2 and failing.last_error == "boom again"
    assert failing.last_success == first.last_success  # errors do not erase past success

    await set_agent_status(sf, "ops", "Idle", ok=True)
    recovered = await _row(sf, "ops")
    assert recovered.error_count == 2  # the count is history, not reset by recovery


async def test_every_bot_visible_after_orchestrator_step(
    sf: SessionFactory, cfg: AppConfig, limits: RiskLimits
) -> None:
    await seed_market(sf, cfg)
    ctx = AgentContext(cfg=cfg, sf=sf, llm=GrokClient(None, "x", "m", cfg.llm))
    await Orchestrator(ctx, limits).step()

    async with _client(create_app(sf)) as c:
        bots = {b["bot"]: b for b in (await c.get("/api/summary")).json()["bots"]}

    for name in ALL_AGENTS:
        assert name in bots, f"{name} missing from dashboard"
    assert bots["market_analyst"]["health"] == "ok"
    assert bots["market_analyst"]["status"] == "Idle"
    assert bots["market_analyst"]["symbol"] is None  # cleared once the cycle finishes
    assert bots["market_analyst"]["last_success_iso"] is not None
    # The pair scanner is off unless enabled in config, and says so rather than disappearing.
    assert bots["market_scanner"]["status"] == "Off"
    assert bots["portfolio"]["status"] == "Idle"

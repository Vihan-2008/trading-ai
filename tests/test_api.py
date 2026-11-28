from __future__ import annotations

import base64

import httpx

from tests.test_integration import seed_market
from trading_ai.api.app import create_app
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.ops import KILL_SWITCH, set_state
from trading_ai.risk.limits import RiskLimits
from trading_ai.risk.service import RiskService


def _client(app) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def _basic(user: str, pw: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


async def test_login_required_when_password_set(sf: SessionFactory) -> None:
    async with _client(create_app(sf, "correct-horse-battery")) as c:
        assert (await c.get("/healthz")).status_code == 200  # health check stays open
        r = await c.get("/")
        assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]
        assert (await c.get("/api/summary", headers=_basic("admin", "wrong"))).status_code == 401
        assert (
            await c.get("/api/summary", headers=_basic("bob", "correct-horse-battery"))
        ).status_code == 401
        assert (
            await c.get("/api/summary", headers=_basic("admin", "correct-horse-battery"))
        ).status_code == 200
        assert (await c.get("/docs")).status_code in (401, 404)


async def test_no_write_endpoints(sf: SessionFactory) -> None:
    app = create_app(sf)
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        assert methods <= {"GET", "HEAD"}, f"{route} allows {methods}"


async def test_summary_empty_db(sf: SessionFactory) -> None:
    async with _client(create_app(sf)) as c:
        d = (await c.get("/api/summary")).json()
    assert d["mode"] == "paper"
    assert d["state"] == "offline"
    assert d["money"]["total_pnl"] == 0
    assert d["positions"] == [] and d["recent_trades"] == []
    assert len(d["ai"]["agents"]) == 6
    page = None
    async with _client(create_app(sf)) as c:
        page = (await c.get("/")).text
    assert "Paper Desk" in page and "PAPER" in page and "/static/dashboard.js" in page


async def test_summary_after_trading(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    from trading_ai.agents.base import AgentContext
    from trading_ai.llm.grok import GrokClient
    from trading_ai.orchestrator.service import Orchestrator

    await seed_market(sf, cfg)
    risk = RiskService(cfg, sf, limits, "h")
    await risk.portfolio_checks(force_snapshot=True)
    ctx = AgentContext(cfg=cfg, sf=sf, llm=GrokClient(None, "x", "m", cfg.llm))
    await Orchestrator(ctx, limits).step()
    await risk.process_pending()
    await risk.portfolio_checks(force_snapshot=True)

    async with _client(create_app(sf, starting_cash=cfg.portfolio.starting_cash)) as c:
        d = (await c.get("/api/summary")).json()
    m = d["money"]
    assert d["trading"]["trades_total"] > 0
    assert d["positions"]
    assert abs(m["equity"] - (m["cash"] + m["invested"])) < 1e-6
    assert abs(m["total_pnl"] - (m["equity"] - m["starting_cash"])) < 1e-6
    assert m["fees_paid"] > 0
    assert d["strategy"]["champion"]["strategy"] == "trend_following"
    assert len(d["equity_curve"]) >= 2

    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": True, "reason": "test"}, "test")
        await s.commit()
    async with _client(create_app(sf)) as c:
        d = (await c.get("/api/summary")).json()
    assert d["state"] == "halted" and "Kill switch" in d["state_message"]


async def test_every_agent_reports_status(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    from trading_ai.agents.base import AgentContext
    from trading_ai.core.ops import beat
    from trading_ai.llm.grok import LLMClient
    from trading_ai.orchestrator.service import Orchestrator

    await seed_market(sf, cfg)
    ctx = AgentContext(cfg=cfg, sf=sf, llm=LLMClient(None, "", "m", cfg.llm))
    orch = Orchestrator(ctx, limits)
    orch._last["research"] = 1e18  # researcher not due yet
    await orch.step()
    await beat(sf, "orchestrator", info=orch.heartbeat_info())

    async with _client(create_app(sf)) as c:
        d = (await c.get("/api/summary")).json()
    states = {a["agent"]: a for a in d["ai"]["agents"]}
    assert states["market_analyst"]["state"] == "active"
    assert states["strategy"]["state"] == "active"
    assert states["evaluator"]["state"] == "active"
    assert states["sentiment"]["state"] == "off"
    assert "needs an AI model key" in states["sentiment"]["summary"]
    assert states["ops"]["state"] == "idle"
    assert states["ops"]["summary"] == "No incidents to analyse"
    assert states["researcher"]["state"] == "waiting"
    assert all(a["summary"] for a in d["ai"]["agents"])
    assert states["ops"]["next_in_s"] is not None
    assert d["ai"]["enabled"] is False and d["ai"]["provider"] == ""

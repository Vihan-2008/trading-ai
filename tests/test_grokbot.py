"""Grok Bot provider: webhook request -> MCP review -> guarded decision; deadlines, caps, auth."""

from __future__ import annotations

import json
import time

import httpx
import pytest
from sqlalchemy import select, update

from tests.desk_fixtures import role_output, seed_pullback
from tests.test_api_v2 import _app
from tests.v2_helpers import (
    ROOT,
    Clock,
    investing_cfg,
    ledger,
    set_crypto,
    setup_books,
    trading_cfg,
)
from trading_ai.core.models import AgentStep, Decision, Job, LLMUsage, PaperFill, PaperOrder
from trading_ai.core.ops import set_state
from trading_ai.desk import grokbot
from trading_ai.desk.budget import Budget
from trading_ai.desk.caller import ModelCaller
from trading_ai.desk.grokbot import GrokBotProvider
from trading_ai.desk.runner import Desk
from trading_ai.desk.scheduler import Scheduler
from trading_ai.markets.fees import load_fee_schedules
from trading_ai.risk.limits import load_limits, order_bounds_dict

HOOK = "https://hooks.example-bot.test/routine/abc"


class FakeRoutine:
    def __init__(self, status: int = 200) -> None:
        self.calls: list[dict] = []
        self.status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append({"url": str(request.url), "auth": request.headers.get("authorization"),
                           "body": json.loads(request.content)})
        return httpx.Response(self.status, json={"ok": True})


def _build(cfg, sf, clock, routine, **over):
    app = cfg.model_copy(update={"desk": cfg.desk.model_copy(update={"provider": "grok_bot", **over})})
    bot = GrokBotProvider(sf, max_reviews_per_day=app.desk.grok_bot_max_reviews_per_day,
                          deadline_trading_s=1200, deadline_investing_s=21600,
                          transport=httpx.MockTransport(routine.handler), clock=clock,
                          max_reviews_per_week=app.desk.grok_bot_max_reviews_per_week,
                          batch_s=app.desk.grok_bot_batch_minutes * 60)
    desk = Desk(app, sf, ModelCaller(app.desk, Budget(app.desk, sf), None), clock=clock, bot=bot)
    return Scheduler(app, sf, desk, order_bounds_dict(load_limits(ROOT / "config" / "risk_limits.yaml")[0]),
                     load_fee_schedules(ROOT / "config" / "fee_schedules.yaml"), clock=clock)


async def _connect(sf) -> str:
    token = await grokbot.new_mcp_token(sf)
    async with sf() as s:
        await set_state(s, grokbot.WEBHOOK_STATE, {"url": HOOK, "key": "routine-key-123456", "set_at": 0}, "test")
        await s.commit()
    return token


async def _wake_jobs(sf) -> None:
    async with sf() as s:
        await s.execute(update(Job).values(run_after=0))
        await s.commit()


def _review(now_iso: str) -> dict:
    r = {role: role_output(role, now_iso) for role in ("news", "chart", "strategist", "skeptic", "lead")}
    return r


async def _mcp(client: httpx.AsyncClient, token: str, method: str, params: dict | None = None, id_: int = 1):
    r = await client.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                          json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})
    return r


async def test_bot_review_flows_through_mcp_into_a_guarded_order(cfg, sf):
    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    last = await seed_pullback(sf, "BTC/USD", clock() - 60)
    await set_crypto(sf, "BTC/USD", last, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    token = await _connect(sf)
    sched = _build(cfg, sf, clock, routine)
    await sched.scan()
    await sched.work()
    assert len(routine.calls) == 1
    call = routine.calls[0]
    assert call["url"] == HOOK and call["auth"] == "Bearer routine-key-123456"
    did = call["body"]["decision_id"]
    assert "key" not in json.dumps(call["body"]).lower() or "routine-key" not in json.dumps(call["body"])
    await sched.work()  # snoozed: nothing happens, no second webhook
    assert len(routine.calls) == 1

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://t") as c:
        init = (await _mcp(c, token, "initialize", {"protocolVersion": "2025-06-18"})).json()
        assert init["result"]["serverInfo"]["name"] == "paper-trading-desk"
        names = [t["name"] for t in (await _mcp(c, token, "tools/list")).json()["result"]["tools"]]
        assert names == ["list_pending_reviews", "get_review_pack", "submit_review"]
        pend = (await _mcp(c, token, "tools/call", {"name": "list_pending_reviews", "arguments": {}})).json()
        assert pend["result"]["structuredContent"]["items"][0]["decision_id"] == did
        pack = (await _mcp(c, token, "tools/call", {"name": "get_review_pack",
                                                    "arguments": {"decision_id": did}})).json()["result"]["structuredContent"]
        assert pack["plan"]["plan:size"] > 0 and "output_schema" in pack and "PAPER" in pack["rules"]
        bad = (await _mcp(c, token, "tools/call", {"name": "submit_review",
                                                   "arguments": {"decision_id": did, "review": {"lead": {}}}})).json()
        assert bad["result"]["isError"] is True
        ok = (await _mcp(c, token, "tools/call", {"name": "submit_review", "arguments": {
            "decision_id": did, "review": _review(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock() - 600)))}})).json()
        assert ok["result"]["structuredContent"]["ok"] is True

    await _wake_jobs(sf)
    await sched.work()
    async with sf() as s:
        d = await s.get(Decision, did)
        steps = {st.role: st for st in (await s.execute(select(AgentStep).where(AgentStep.decision_id == did))).scalars()}
        order = (await s.execute(select(PaperOrder).where(PaperOrder.decision_id == did))).scalars().one()
        usage = (await s.execute(select(LLMUsage))).scalars().all()
    assert d.status == "executed" and d.action == "enter"
    assert {st.provider for r, st in steps.items() if r != "scout"} == {"grok_bot"}
    assert d.final["guards"]["size_multiplier_applied"] == pytest.approx(0.8)
    assert d.final["guards"]["max_entry_price"] == pytest.approx(last * 1.005, rel=1e-6)  # Bot's looser limit ignored
    assert all(u.provider == "grok_bot" and u.cost_usd == 0 for u in usage)
    await led.step()
    async with sf() as s:
        assert (await s.execute(select(PaperFill).where(PaperFill.order_id == order.id))).scalars().one()


async def test_missed_deadline_resends_once_then_falls_back(cfg, sf):
    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    last = await seed_pullback(sf, "BTC/USD", clock() - 60)
    await set_crypto(sf, "BTC/USD", last, clock())
    await ledger(cfg, sf, clock).step()
    await _connect(sf)
    sched = _build(cfg, sf, clock, routine)
    await sched.scan()
    await sched.work()
    clock.advance(1201)  # deadline passed, no review: resend (xAI notes some runs are not retried)
    await _wake_jobs(sf)
    await sched.work()
    assert len(routine.calls) == 2
    clock.advance(1201)
    await _wake_jobs(sf)
    await sched.work()
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
        lead = (await s.execute(select(AgentStep).where(AgentStep.role == "lead"))).scalars().one()
    assert d.status == "deferred" and "grok_bot" in lead.fallback
    assert len(routine.calls) == 2


async def test_not_connected_or_capped_falls_back_without_waiting(cfg, sf):
    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 5_000,
                            "config": investing_cfg({"BTC/USD": 1.0}, start_immediately=True)}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    sched = _build(cfg, sf, clock, routine)  # no webhook stored: not connected
    await sched.scan()
    await sched.work()
    await led.step()
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "scheduled_purchase"))).scalars().one()
    # Bot reviews investing, but it is not connected: the purchase runs as the owner's rule, flagged degraded.
    assert routine.calls == [] and d.status == "executed"
    assert any("desk lead unavailable (plan executed as a user rule)" in x for x in d.degraded)


async def test_mcp_auth_origin_and_dashboard_password(cfg, sf):
    from trading_ai.api.app import create_app
    from trading_ai.api.v2 import V2Context
    from trading_ai.risk.limits import load_limits

    token = await _connect(sf)
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    app = create_app(sf, "a-long-dashboard-password", v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                                                   budget_summary=Budget(cfg.desk, sf).summary))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await _mcp(c, "wrong-token", "tools/list")).status_code == 401
        assert (await _mcp(c, token, "tools/list")).status_code == 200  # bearer works without the dashboard login
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 403
        assert (await c.get("/api/v2/overview")).status_code == 401  # the dashboard still needs its password
        note = await c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                            json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note.status_code == 202


async def test_rules_only_mode_trades_with_no_ai_and_no_outage_labels(cfg, sf):
    """Owner option: work without Grok Bot. Rules decide (not 'degraded'); zero model/webhook calls."""
    from trading_ai.core.ops import set_state
    from trading_ai.desk.runner import PROVIDER_STATE

    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    last = await seed_pullback(sf, "BTC/USD", clock() - 60)
    await set_crypto(sf, "BTC/USD", last, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _connect(sf)  # even with Grok Bot connected, the user's choice wins
    async with sf() as s:
        await set_state(s, PROVIDER_STATE, {"provider": "rules", "ts": clock()}, "user")
        await s.commit()
    sched = _build(cfg, sf, clock, routine)
    await sched.scan()
    await sched.work()
    await led.step()
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
        steps = (await s.execute(select(AgentStep).where(AgentStep.decision_id == d.id))).scalars().all()
        fills = (await s.execute(select(PaperFill))).scalars().all()
        usage = (await s.execute(select(LLMUsage))).scalars().all()
    assert routine.calls == [] and usage == []
    assert d.status == "executed" and d.action == "enter" and not d.degraded or d.degraded == ["forecast unavailable"]
    assert {st.status for st in steps} <= {"rules", "skipped"} and len(fills) == 1
    assert "rules" in d.final["rationale"]



async def _two_candidates(cfg, sf, clock):
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000,
                            "config": trading_cfg(["BTC/USD", "ETH/USD"])}])
    for sym, seed, base in (("BTC/USD", 1, 50_000.0), ("ETH/USD", 1, 2_500.0)):
        last = await seed_pullback(sf, sym, clock() - 60, seed=seed, base=base)
        await set_crypto(sf, sym, last, clock())
    await ledger(cfg, sf, clock).step()
    await _connect(sf)


async def test_one_run_reviews_every_waiting_decision_in_the_window(cfg, sf):
    """Usage: two candidates in the same 30-minute window cost ONE routine run, not two."""
    clock = Clock(time.time())
    routine = FakeRoutine()
    await _two_candidates(cfg, sf, clock)
    sched = _build(cfg, sf, clock, routine)
    res = await sched.scan()
    assert res["trading:crypto"]["candidates"] == 2
    await sched.work()
    await _wake_jobs(sf)
    await sched.work()
    assert len(routine.calls) == 1  # the second decision queued inside the window: no second run
    pend = await grokbot.pending_reviews(sf)
    assert len(pend) == 2  # the one run lists (and reviews) both decisions


async def test_caps_protect_the_weekly_usage_pool(cfg, sf):
    clock = Clock(time.time())
    routine = FakeRoutine()
    await _two_candidates(cfg, sf, clock)
    sched = _build(cfg, sf, clock, routine, grok_bot_max_reviews_per_week=0)
    await sched.scan()
    await sched.work()
    async with sf() as s:
        ds = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().all()
        lead = (await s.execute(select(AgentStep).where(AgentStep.role == "lead"))).scalars().first()
    assert routine.calls == []
    assert all(d.status == "deferred" for d in ds) and "weekly Grok Bot run cap" in lead.fallback


async def test_no_run_is_spent_when_the_rules_already_skip(cfg, sf):
    """A falling market: the coded setup exists but the trend filter fails -> skip without a Bot run."""
    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    from trading_ai.core.db import upsert
    from trading_ai.core.models import Candle

    async with sf() as s:  # a steady decline: EMA20 below EMA50, so the trend filter fails
        end, step = clock() - 60, 3600.0
        rows = [{"symbol": "BTC/USD", "interval_min": 60, "ts": end - step - (299 - i) * step,
                 "open": 50_000 * 0.997 ** i, "high": 50_000 * 0.997 ** i * 1.001,
                 "low": 50_000 * 0.997 ** (i + 1) * 0.999, "close": 50_000 * 0.997 ** (i + 1), "volume": 5.0}
                for i in range(300)]
        await upsert(s, Candle, rows, ["symbol", "interval_min", "ts"], ["open", "high", "low", "close", "volume"])
        await s.commit()
    await set_crypto(sf, "BTC/USD", 50_000 * 0.997 ** 300, clock())
    await ledger(cfg, sf, clock).step()
    await _connect(sf)
    sched = _build(cfg, sf, clock, routine)
    async with sf() as s:  # inject a candidate on a bearish series directly (the scanner found a setup)
        s.add(Decision(event_key="trade:test:bear", book_id="trading:crypto", symbol="BTC/USD", kind="trade_entry",
                       trigger={"setup": "range_mean_reversion", "interval_min": 60, "fee_rate": 0.0082},
                       status="queued", created_at=clock(), cost_usd=0.0))
        await s.commit()
        did = (await s.execute(select(Decision.id).where(Decision.event_key == "trade:test:bear"))).scalar()
    d = await sched.desk.run(did)
    assert routine.calls == []
    assert d.status in ("skipped",) and ("no Grok Bot run spent" in str(d.final) or "code plan" in str(d.final))


async def test_bot_investing_review_tilts_and_buys_researched_opportunities(cfg, sf):
    """Owner request: use Grok Bot for investments, let it add profitable opportunities (incl. names
    politicians/major funds bought). Code bounds every number; the ledger re-checks everything."""
    from trading_ai.core.models import ProtectiveOrder
    from trading_ai.modes.investing import rebalance_check

    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 10_000,
                            "config": investing_cfg({"BTC/USD": 0.6, "ETH/USD": 0.4}, start_immediately=True)}])
    for sym, px in (("BTC/USD", 50_000.0), ("ETH/USD", 2_500.0), ("SOL/USD", 150.0)):
        await set_crypto(sf, sym, px, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    token = await _connect(sf)
    sched = _build(cfg, sf, clock, routine)
    await sched.scan()
    await sched.work()
    did = routine.calls[0]["body"]["decision_id"]
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock() - 3600))
    review = _review(now_iso)
    review["strategist"]["size_multiplier"] = 1.0
    review["lead"]["size_multiplier"] = 1.0
    review["lead"]["evidence_refs"] = ["plan:leg0"]
    review["investing"] = {
        "allocation": [{"symbol": "BTC/USD", "notional": 99_999.0}],  # absurd tilt: code bounds it to 1.5x
        "opportunities": [
            {"symbol": "SOL/USD", "notional": 5_000.0, "thesis": "large fund disclosed a new position (13F)",
             "expected_return_pct": 0.20, "horizon_days": 120, "evidence_refs": ["news:n0"]},
            {"symbol": "ETH/USD", "notional": 100.0, "thesis": "short squeeze", "expected_return_pct": 0.3,
             "horizon_days": 3, "evidence_refs": ["news:n0"]},  # too short: rejected
        ]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://t") as c:
        ok = (await _mcp(c, token, "tools/call", {"name": "submit_review",
                                                  "arguments": {"decision_id": did, "review": review}})).json()
    assert ok["result"]["structuredContent"]["ok"] is True
    await _wake_jobs(sf)
    await sched.work()
    await led.step()
    async with sf() as s:
        d = await s.get(Decision, did)
        orders = (await s.execute(select(PaperOrder).where(PaperOrder.decision_id == did))).scalars().all()
        fills = (await s.execute(select(PaperFill))).scalars().all()
        prot = (await s.execute(select(ProtectiveOrder))).scalars().all()
    notes = d.final["guards"]["investing_advice"]
    assert any("SOL/USD" in n and "satellite" in n for n in notes)
    assert any("ETH/USD rejected: horizon" in n for n in notes)
    sol = [o for o in orders if o.symbol == "SOL/USD"]
    assert sol and sol[0].notional <= 0.10 * 10_000 + 1e-6  # satellite allowance 10% of the book
    assert {f.symbol for f in fills} >= {"BTC/USD", "ETH/USD", "SOL/USD"}, [(o.symbol, o.status, o.status_reason) for o in orders]
    assert sorted(p.kind for p in prot if p.symbol == "SOL/USD") == ["stop", "time"]
    assert not [p for p in prot if p.symbol in ("BTC/USD", "ETH/USD")]  # core holdings: no stops
    btc_planned = 0.6 * 0.95 * 10_000
    btc_spent = sum(o.notional for o in orders if o.symbol == "BTC/USD")
    assert btc_spent <= 1.5 * btc_planned + 1e-6
    # Rebalancing never sells the satellite position.
    from trading_ai.modes.config import InvestingConfig

    ic = InvestingConfig.model_validate(investing_cfg({"BTC/USD": 0.6, "ETH/USD": 0.4}).model_dump())
    plan = rebalance_check(ic, 100.0, {"BTC/USD": 6000.0, "ETH/USD": 2000.0, "SOL/USD": 1000.0}, True, 5000.0)
    assert all(leg.symbol != "SOL/USD" for leg in plan.legs)


async def test_bot_investing_news_covers_the_largest_legs_once(cfg, sf):
    """The Bot reviews news for the largest purchases (not the first ones alphabetically) in one pass;
    no asset it covered may then be reported as "news unavailable"."""
    clock = Clock(time.time())
    routine = FakeRoutine()
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 10_000,
                            "config": investing_cfg({"BTC/USD": 0.2, "ETH/USD": 0.3, "SOL/USD": 0.5},
                                                    start_immediately=True)}])
    for sym, px in (("BTC/USD", 50_000.0), ("ETH/USD", 2_500.0), ("SOL/USD", 150.0)):
        await set_crypto(sf, sym, px, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    token = await _connect(sf)
    sched = _build(cfg, sf, clock, routine)
    await sched.scan()
    await sched.work()
    did = routine.calls[0]["body"]["decision_id"]
    async with sf() as s:
        pack = (await s.get(Decision, did)).plan["review_pack"]
    assert pack["assets_for_news"] == ["SOL/USD", "ETH/USD", "BTC/USD"]
    review = _review(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock() - 3600)))
    review["strategist"]["size_multiplier"] = 1.0
    review["lead"]["size_multiplier"] = 1.0
    review["lead"]["evidence_refs"] = ["plan:leg0"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://t") as c:
        ok = (await _mcp(c, token, "tools/call", {"name": "submit_review",
                                                  "arguments": {"decision_id": did, "review": review}})).json()
    assert ok["result"]["structuredContent"]["ok"] is True
    await _wake_jobs(sf)
    await sched.work()
    async with sf() as s:
        d = await s.get(Decision, did)
        news = (await s.execute(select(AgentStep).where(AgentStep.decision_id == did,
                                                        AgentStep.role == "news"))).scalars().all()
    assert d.status == "executed", (d.status, d.degraded)
    assert not [x for x in d.degraded or [] if "news unavailable" in x], d.degraded
    assert [(n.seq, n.provider) for n in news] == [(0, "grok_bot")]


async def test_ledger_refuses_satellite_buys_the_decision_did_not_accept(cfg, sf):
    clock = Clock(time.time())
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 10_000,
                            "config": investing_cfg({"BTC/USD": 1.0})}])
    await set_crypto(sf, "SOL/USD", 150.0, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    async with sf() as s:
        s.add(PaperOrder(idempotency_key="forged-sat", book_id="investing:crypto", symbol="SOL/USD", side="buy",
                         purpose="opportunity_buy", notional=500, reduce_only=False, status="pending",
                         created_by="desk", created_at=clock(), conditions={"satellite": True}))
        await s.commit()
    await led.step()
    async with sf() as s:
        o = (await s.execute(select(PaperOrder).where(PaperOrder.idempotency_key == "forged-sat"))).scalars().one()
    assert o.status == "rejected" and "configured assets" in o.status_reason

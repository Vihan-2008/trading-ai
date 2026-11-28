"""Six-role desk: event-driven decisions, fallbacks, budget, replay, scheduling — all offline."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import func, select

from tests.desk_fixtures import FakeXAI, seed_flat, seed_pullback
from tests.v2_helpers import (
    ROOT,
    Clock,
    investing_cfg,
    ledger,
    set_crypto,
    setup_books,
    trading_cfg,
)
from trading_ai.core.config import AppConfig
from trading_ai.core.models import (
    AgentStep,
    BookPosition,
    Decision,
    Job,
    LLMUsage,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.desk import jobs
from trading_ai.desk.budget import Budget
from trading_ai.desk.caller import ModelCaller
from trading_ai.desk.runner import Desk
from trading_ai.desk.scheduler import Scheduler
from trading_ai.markets.fees import load_fee_schedules
from trading_ai.risk.limits import load_limits, order_bounds_dict

MONDAY_1105 = 1_794_830_700.0  # 2026-11-16 11:05 UTC


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def build(cfg: AppConfig, sf, clock: Clock, fake: FakeXAI | None, **desk_over) -> tuple[Desk, Scheduler]:
    dcfg = cfg.desk.model_copy(update=desk_over) if desk_over else cfg.desk
    app = cfg.model_copy(update={"desk": dcfg})
    caller = ModelCaller(dcfg, Budget(dcfg, sf), fake.client() if fake else None, sleep=_nosleep)
    desk = Desk(app, sf, caller, forecast_policy=None, clock=clock)
    sched = Scheduler(app, sf, desk, order_bounds_dict(load_limits(ROOT / "config" / "risk_limits.yaml")[0]),
                      load_fee_schedules(ROOT / "config" / "fee_schedules.yaml"), clock=clock)
    return desk, sched


async def _nosleep(_s: float) -> None:
    return None


async def _count(sf, model, *where) -> int:
    async with sf() as s:
        q = select(func.count()).select_from(model)
        for w in where:
            q = q.where(w)
        return int((await s.execute(q)).scalar() or 0)


async def _trading_setup(cfg, sf, clock):
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])},
                           {"book_id": "investing:crypto", "capital": 5_000,
                            "config": investing_cfg({"BTC/USD": 1.0})}])
    last = await seed_pullback(sf, "BTC/USD", clock() - 60)
    await set_crypto(sf, "BTC/USD", last, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    return led, last


async def test_trading_opportunity_runs_desk_enters_and_exits(cfg, sf):
    clock = Clock()
    fake = FakeXAI(_iso(clock() - 600))
    led, last = await _trading_setup(cfg, sf, clock)
    _, sched = build(cfg, sf, clock, fake)
    res = await sched.scan()
    assert res["trading:crypto"]["candidates"] == 1
    assert await sched.work() == 1
    # Scout signals agreed -> no scout call. News, chart, strategist, skeptic, lead were called.
    assert fake.roles() == ["news", "chart", "strategist", "skeptic", "lead"]
    efforts = {c["role"]: c["effort"] for c in fake.calls}
    assert efforts == {"news": "low", "chart": "medium", "strategist": "medium", "skeptic": "medium", "lead": "medium"}
    assert all(c["store"] is False and c["model"] == "grok-4.7" for c in fake.calls)
    assert fake.calls[0]["tools"] == [{"type": "web_search"}]
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
        steps = {st.role: st for st in (await s.execute(select(AgentStep).where(AgentStep.decision_id == d.id))).scalars()}
        order = (await s.execute(select(PaperOrder).where(PaperOrder.decision_id == d.id))).scalars().one()
    assert d.status == "executed" and d.action == "enter" and d.cost_usd > 0
    assert set(steps) == {"scout", "news", "chart", "strategist", "skeptic", "lead"}
    assert steps["scout"].status == "skipped" and not steps["scout"].used_llm
    assert "ind:bogus" in steps["chart"].output["_dropped_unknown_refs"]  # unknown refs removed
    assert steps["news"].output["items"][0]["verified"] is True
    assert "forecast unavailable" in d.degraded
    g = d.final["guards"]
    assert g["size_multiplier_applied"] == pytest.approx(0.8)
    assert g["max_entry_price"] == pytest.approx(last * 1.005, rel=1e-6)  # the model's looser limit was ignored
    assert order.conditions["stop_price"] < last < order.conditions["target_price"]

    await led.step()  # risk engine + paper broker fill the entry
    async with sf() as s:
        o = await s.get(PaperOrder, order.id)
        assert o.status == "filled"
        stop = (await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.kind == "stop"))).scalars().one()
    clock.advance(120)
    await set_crypto(sf, "BTC/USD", stop.trigger_price * 0.995, clock())
    await led.step()
    async with sf() as s:
        p = await s.get(BookPosition, ("trading:crypto", "BTC/USD"))
        sells = (await s.execute(select(PaperFill).where(PaperFill.side == "sell"))).scalars().all()
    assert p.qty == 0 and len(sells) == 1 and sells[0].realized_pnl < 0 and sells[0].fee > 0

    # Replaying the same candle event creates nothing and costs nothing.
    calls = len(fake.calls)
    await sched.scan()
    await sched.work()
    assert len(fake.calls) == calls
    assert await _count(sf, Decision, Decision.kind == "trade_entry") == 1


async def test_quiet_interval_makes_zero_model_calls(cfg, sf):
    clock = Clock()
    fake = FakeXAI(_iso(clock()))
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    await seed_flat(sf, "BTC/USD", clock() - 60, 60)
    led = ledger(cfg, sf, clock)
    await led.step()
    _, sched = build(cfg, sf, clock, fake)
    for _ in range(5):
        await sched.scan()
        await sched.work()
        clock.advance(30)
    assert fake.calls == []
    assert await _count(sf, Decision) == 0 and await _count(sf, Job) == 0


async def test_crash_after_order_accepted_before_ack_fills_once_without_new_spend(cfg, sf):
    clock = Clock()
    fake = FakeXAI(_iso(clock() - 600))
    led, _ = await _trading_setup(cfg, sf, clock)
    desk, sched = build(cfg, sf, clock, fake)
    await sched.scan()
    job = await jobs.claim(sf, "worker-1", 600, ("decision",))
    assert job is not None
    await desk.run(job.payload["decision_id"])  # orders written...
    await led.step()  # ...and filled; then the worker dies before jobs.complete()
    calls, spend = len(fake.calls), await _count(sf, LLMUsage)
    # A restarted worker reclaims the job once the lease expires and replays it.
    again = await jobs.claim(sf, "worker-2", 600, ("decision",), now=time.time() + 601)
    assert again is not None and again.id == job.id
    await desk.run(again.payload["decision_id"])
    assert await jobs.complete(sf, again.id, "worker-2")
    await led.step()
    assert await _count(sf, PaperFill) == 1 and await _count(sf, PaperOrder) == 1
    assert len(fake.calls) == calls and await _count(sf, LLMUsage) == spend


async def test_grok_timeout_falls_back_and_defers_new_exposure(cfg, sf):
    clock = Clock()
    fake = FakeXAI(_iso(clock()), fail={"*": "timeout"})
    await _trading_setup(cfg, sf, clock)
    _, sched = build(cfg, sf, clock, fake)
    await sched.scan()
    await sched.work()
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
        steps = {st.role: st for st in (await s.execute(select(AgentStep).where(AgentStep.decision_id == d.id))).scalars()}
        usage = (await s.execute(select(LLMUsage))).scalars().all()
    assert d.status == "deferred" and d.action == "defer"
    assert "desk lead unavailable" in d.degraded and "news unavailable for BTC/USD" in d.degraded
    assert steps["lead"].status == "fallback" and "timeout" in steps["lead"].fallback
    assert steps["news"].output["status"] == "unavailable"
    assert await _count(sf, PaperOrder) == 0
    # Two attempts per call, each charged at its worst-case reservation (outcome unknown).
    assert usage and all(u.status == "settled" and u.cost_usd == u.est_cost_usd for u in usage)


async def test_missing_key_uses_deterministic_fallbacks_and_spends_nothing(cfg, sf):
    clock = Clock()
    await _trading_setup(cfg, sf, clock)
    _, sched = build(cfg, sf, clock, None)
    await sched.scan()
    await sched.work()
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
        lead = (await s.execute(select(AgentStep).where(AgentStep.role == "lead"))).scalars().one()
    assert d.status == "deferred" and "missing_credentials" in lead.fallback
    assert await _count(sf, LLMUsage) == 0


async def test_budget_exhausted_defers_new_exposure_keeps_protective_exits(cfg, sf):
    clock = Clock()
    fake = FakeXAI(_iso(clock()))
    led, last = await _trading_setup(cfg, sf, clock)
    async with sf() as s:  # an open trade with a stop, from before the budget ran out
        s.add(PaperOrder(idempotency_key="pre", book_id="trading:crypto", symbol="BTC/USD", side="buy", purpose="entry",
                         notional=500, reduce_only=False, status="pending", created_by="test", created_at=clock(),
                         conditions={"stop_price": last * 0.97}))
        await s.commit()
    await led.step()
    _, sched = build(cfg, sf, clock, fake, daily_usd=0.0001)
    await sched.scan()
    await sched.work()
    assert fake.calls == []  # nothing was sent: the reservation failed first
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().first()
        lead = (await s.execute(select(AgentStep).where(AgentStep.role == "lead"))).scalars().first()
    if d is not None:  # the scan may skip if the book already holds the symbol
        assert d.status in ("deferred", "skipped")
        if lead:
            assert "budget_exhausted" in lead.fallback
    clock.advance(60)
    await set_crypto(sf, "BTC/USD", last * 0.96, clock())
    await led.step()  # the stop still fires with no AI at all
    async with sf() as s:
        p = await s.get(BookPosition, ("trading:crypto", "BTC/USD"))
    assert p.qty == 0


async def test_stale_candles_create_no_event(cfg, sf):
    clock = Clock()
    fake = FakeXAI(_iso(clock()))
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    await seed_pullback(sf, "BTC/USD", clock() - 5 * 3600)  # feed stopped 5 hours ago
    await ledger(cfg, sf, clock).step()
    _, sched = build(cfg, sf, clock, fake)
    res = await sched.scan()
    assert res["trading:crypto"]["candidates"] == 0
    assert "min old" in res["trading:crypto"]["stale"][0]
    assert fake.calls == []


async def test_investing_scheduled_purchase_once_then_rebalance_evaluated(cfg, sf):
    clock = Clock(MONDAY_1105 - 4 * 86400)  # book created the Thursday before
    fake = FakeXAI(_iso(MONDAY_1105 - 3600))
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 10_000,
                            "config": investing_cfg({"BTC/USD": 0.6, "ETH/USD": 0.4}, max_order_notional=5000)}])
    led = ledger(cfg, sf, clock)
    await led.step()
    clock.t = MONDAY_1105
    for sym, px in (("BTC/USD", 50_000.0), ("ETH/USD", 2_500.0)):
        await set_crypto(sf, sym, px, clock())
        await seed_flat(sf, sym, clock(), 1440, n=60, price=px)
    _, sched = build(cfg, sf, clock, fake)
    await sched.scan()
    await sched.work()
    await led.step()
    await sched.scan()  # same weekly period: no second purchase
    await sched.work()
    async with sf() as s:
        buys = (await s.execute(select(Decision).where(Decision.kind == "scheduled_purchase"))).scalars().all()
        fills = (await s.execute(select(PaperFill))).scalars().all()
        rb = (await s.execute(select(Decision).where(Decision.kind == "rebalance"))).scalars().all()
    assert len(buys) == 1 and buys[0].status == "executed"
    assert {f.symbol for f in fills} == {"BTC/USD", "ETH/USD"}
    spent = sum(f.notional for f in fills)
    # 5% cash reserve kept, room for the 82 bps round-trip fee, and the Lead's 0.8 size multiplier applied
    assert spent == pytest.approx(0.8 * 10_000 * 0.95 / 1.0082, rel=0.01)
    assert buys[0].final["guards"]["size_multiplier_applied"] == pytest.approx(0.8)
    assert rb and rb[0].action == "hold"  # evaluated, explained
    # Next day: drift is small -> rebalance evaluated in code, explained, no model call.
    calls = len(fake.calls)
    clock.advance(86400)
    for sym, px in (("BTC/USD", 50_500.0), ("ETH/USD", 2_480.0)):
        await set_crypto(sf, sym, px, clock())
    await sched.scan()
    await sched.work()
    async with sf() as s:
        latest = (await s.execute(select(Decision).where(Decision.kind == "rebalance")
                                  .order_by(Decision.id.desc()))).scalars().first()
    assert latest.action == "hold" and "below the 5% threshold" in latest.final["rationale"]
    assert len(fake.calls) == calls


async def test_cost_gate_stops_candidate_before_any_model_call(cfg, sf):
    """Replay evidence (docs/STRATEGY_EVAL.md): setups whose target cannot pay 3x the round-trip cost
    lose after fees. Such a candidate must end in code, with zero model calls and zero spend."""
    clock = Clock()
    fake = FakeXAI(_iso(clock()))
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000,
                            "config": trading_cfg(["BTC/USD"], min_reward_cost_ratio=3.0)}])
    last = await seed_pullback(sf, "BTC/USD", clock() - 60)
    await set_crypto(sf, "BTC/USD", last, clock())
    await ledger(cfg, sf, clock).step()
    _, sched = build(cfg, sf, clock, fake)
    await sched.scan()
    await sched.work()
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
    assert d.status == "skipped" and "no edge after fees" in d.final["reason"]
    assert fake.calls == [] and await _count(sf, LLMUsage) == 0 and d.cost_usd == 0


async def test_new_investing_book_deploys_initial_capital_once_when_asked(cfg, sf):
    clock = Clock(MONDAY_1105 - 3 * 86400)  # a Friday: the weekly Monday purchase is days away
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 5_000,
                            "config": investing_cfg({"BTC/USD": 1.0}, start_immediately=True, ai_review="off")}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    _, sched = build(cfg, sf, clock, None)
    for _ in range(3):
        await sched.scan()
        await sched.work()
        await led.step()
    async with sf() as s:
        buys = (await s.execute(select(Decision).where(Decision.kind == "scheduled_purchase"))).scalars().all()
    assert len(buys) == 1 and buys[0].event_key.endswith(":purchase:initial") and buys[0].status == "executed"
    assert await _count(sf, PaperFill) >= 1


@pytest.mark.parametrize("capital", [20.0, 1_000_000.0])
async def test_auto_limits_scale_from_twenty_dollars_to_a_million(cfg, sf, capital):
    """Owner requirement: limits respond to the amount in the book. $20 must invest (venue minimum
    $0.50, not a fixed $20); a $1M book is capped at 50% of equity per investing order."""
    clock = Clock(MONDAY_1105 - 3 * 86400)
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": capital,
                            "config": investing_cfg({"BTC/USD": 0.6, "ETH/USD": 0.4}, start_immediately=True,
                                                    ai_review="off")}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    await set_crypto(sf, "ETH/USD", 2_500, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    from trading_ai.risk.limits import load_limits, order_bounds_dict

    limits, _ = load_limits(ROOT / "config" / "risk_limits.yaml")
    _, sched = build(cfg, sf, clock, None)
    sched.hard = order_bounds_dict(limits)
    await sched.scan()
    await sched.work()
    await led.step()
    async with sf() as s:
        fills = (await s.execute(select(PaperFill))).scalars().all()
        orders = (await s.execute(select(PaperOrder))).scalars().all()
    assert fills, [(o.status, o.status_reason) for o in orders]
    spent = sum(f.notional + f.fee for f in fills)
    assert spent == pytest.approx(capital * 0.95, rel=0.02)  # everything above the 5% reserve is invested
    assert max(o.notional or 0 for o in orders) <= 0.5 * capital + 1e-6  # relative per-order cap


async def test_custom_limits_use_the_numbers_the_user_enters(cfg, sf):
    from trading_ai.modes.trading import plan_entry

    auto = trading_cfg(["BTC/USD"], max_order_notional=100.0)
    custom = trading_cfg(["BTC/USD"], max_order_notional=100.0, limits_mode="custom")
    kw = dict(equity=10_000, cash=10_000, price=100.0, atr=0.5, gross_exposure=0, open_positions=0,
              max_order_hard=2_500.0, fee_rate=0.0)
    assert plan_entry(custom, **kw).notional == pytest.approx(100.0)  # the user's own cap
    assert plan_entry(auto, **kw).notional > 100.0  # auto: the user number is ignored, hard 25% of equity applies

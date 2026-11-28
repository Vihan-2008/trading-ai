"""The fund layer: sleeve split policy, the drawdown brake, and the ledger applying both exactly once."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import func, select

from tests.v2_helpers import Clock, investing_cfg, ledger, set_crypto, setup_books, trading_cfg
from trading_ai.core.models import Book, CashMovement, Decision, FundState, PaperFill, PaperOrder
from trading_ai.core.ops import TRADING_PAUSED, set_state
from trading_ai.fund import metrics, policy
from trading_ai.fund.config import FundConfigModel
from trading_ai.modes.requests import fund_config, save_fund_config

DAY = 86400.0


# ---------------------------------------------------------------- policy
def test_target_keeps_prior_until_enough_history() -> None:
    cfg = FundConfigModel()
    assert policy.target_weight(0.3, 3.0, 0.0, 10, cfg) == 0.3
    assert policy.target_weight(0.9, None, None, 400, cfg) == 0.9  # the owner's own split is never overridden


def test_split_outside_the_band_is_kept_and_only_tilts_back() -> None:
    cfg = FundConfigModel()
    assert policy.target_weight(0.67, 50.0, -50.0, 10_000, cfg) == 0.67  # cannot rise past the owner's split
    assert policy.target_weight(0.67, -50.0, 50.0, 10_000, cfg) == pytest.approx(0.67 - cfg.max_tilt)


def test_target_tilt_is_bounded() -> None:
    cfg = FundConfigModel()
    t = policy.target_weight(0.3, 50.0, -50.0, 10_000, cfg)
    assert t == pytest.approx(0.3 + cfg.max_tilt)
    t = policy.target_weight(0.12, -50.0, 50.0, 10_000, cfg)
    assert t == cfg.min_w


def test_custom_weight_wins() -> None:
    cfg = FundConfigModel(mode="custom", custom_trading_weight=0.45)
    assert policy.target_weight(0.3, None, None, 0, cfg) == 0.45
    with pytest.raises(ValueError):
        FundConfigModel(mode="custom")


@given(nav=st.floats(100, 1e7), cur=st.floats(0, 1), tgt=st.floats(0, 1), fi=st.floats(-1e6, 1e7),
       ft=st.floats(-1e6, 1e7))
def test_shift_never_exceeds_free_cash_or_cap(nav, cur, tgt, fi, ft) -> None:
    cfg = FundConfigModel()
    sh = policy.plan_shift(nav, cur * nav, tgt, fi, ft, cfg)
    if sh is None:
        assert abs(cur - tgt) <= cfg.drift_band + 1e-12
        return
    free = fi if sh.src == "investing" else ft
    assert sh.amount <= max(0.0, free) + 0.01
    assert sh.amount <= cfg.max_shift_pct * nav + 0.01
    assert sh.amount >= 0


@given(dds=st.lists(st.floats(0, 0.5), min_size=1, max_size=40), step=st.floats(0, 3 * DAY))
def test_brake_only_lowers_and_recovers_one_step_at_a_time(dds, step) -> None:
    level, since = 0, 1e9
    for dd in dds:
        new = policy.next_level(dd, level, since)
        assert policy.brake_mult(new) <= 1.0
        assert new >= level - 1  # never more than one step back up
        if new < level:
            assert since >= policy.RECOVER_WAIT_S
        since = 0.0 if new != level else since + step
        level = new


def test_metrics_are_flow_adjusted() -> None:
    a = metrics.daily_points([(0.0, 100.0, 100.0), (DAY, 110.0, 110.0), (2 * DAY, 121.0, 110.0)])
    r = metrics.returns(metrics.combine([a]))
    assert r == pytest.approx([0.0, 0.1])  # the contribution on day 1 is not a gain
    assert metrics.sharpe(r, 365) is None  # too little history


# ---------------------------------------------------------------- ledger
@pytest.fixture
def clock() -> Clock:
    return Clock()


async def _world(cfg, sf, clock, inv=7000.0, trd=3000.0):
    await setup_books(sf, [
        {"book_id": "investing:crypto", "capital": inv, "config": investing_cfg({"BTC/USD": 1.0})},
        {"book_id": "trading:crypto", "capital": trd, "config": trading_cfg(["BTC/USD"])},
    ])
    await set_crypto(sf, "BTC/USD", 50_000.0, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    return led


async def _fund_moves(sf) -> list[CashMovement]:
    async with sf() as s:
        return list((await s.execute(select(CashMovement).where(CashMovement.requested_by == "fund"))).scalars())


async def _decisions(sf, kind) -> list[Decision]:
    async with sf() as s:
        return list((await s.execute(select(Decision).where(Decision.kind == kind).order_by(Decision.id))).scalars())


async def _custom(sf, w) -> None:
    async with sf() as s:
        await save_fund_config(s, "crypto", FundConfigModel(mode="custom", custom_trading_weight=w), "test")
        await s.commit()


async def _total_cash(sf) -> float:
    async with sf() as s:
        return float(await s.scalar(select(func.sum(Book.cash))) or 0.0)


async def test_starting_split_is_kept_and_nothing_moves(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    clock.advance(3601)  # the books were funded after the first look: it looks again within the hour
    await led.step()
    async with sf() as s:
        fs = await s.get(FundState, "crypto")
        assert fs is not None and fs.prior_trading_weight == pytest.approx(0.3)
        assert (await fund_config(s, "crypto")).mode == "auto"
    clock.advance(DAY)
    await led.step()
    assert await _fund_moves(sf) == []


async def test_custom_split_moves_one_bounded_step_per_week(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _custom(sf, 0.5)
    before = await _total_cash(sf)
    clock.advance(DAY)
    await led.step()
    moves = await _fund_moves(sf)
    assert len(moves) == 2 and {m.kind for m in moves} == {"transfer_out", "transfer_in"}
    out = next(m for m in moves if m.kind == "transfer_out")
    assert out.book_id == "investing:crypto" and out.amount == pytest.approx(-200.0)  # 2% of 10,000
    assert await _total_cash(sf) == pytest.approx(before)
    (d,) = await _decisions(sf, "fund_rebalance")
    assert d.status == "executed" and d.book_id == "fund:crypto"
    assert "Moved $200.00 from Investing to Trading" in d.final["reason_text"]
    clock.advance(DAY)  # Sunday: the same ISO week, no second move
    await led.step()
    assert len(await _fund_moves(sf)) == 2
    async with sf() as s:
        inv, trd = await s.get(Book, "investing:crypto"), await s.get(Book, "trading:crypto")
        assert inv.net_contributed == pytest.approx(6800.0) and trd.net_contributed == pytest.approx(3200.0)
    clock.advance(DAY)  # Monday: a new week, one more step
    await led.step()
    assert len(await _fund_moves(sf)) == 4


async def test_paused_or_busy_books_move_nothing(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _custom(sf, 0.5)
    async with sf() as s:
        await set_state(s, TRADING_PAUSED, {"active": True, "reason": "test"}, "test")
        await s.commit()
    clock.advance(DAY)
    await led.step()
    assert await _fund_moves(sf) == []
    async with sf() as s:
        await set_state(s, TRADING_PAUSED, {"active": False}, "test")
        s.add(Decision(event_key="busy", book_id="investing:crypto", kind="scheduled_purchase", status="running",
                       created_at=clock()))
        await s.commit()
    clock.advance(DAY)
    await led.step()
    assert await _fund_moves(sf) == []


async def test_mode_off_writes_nothing(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    async with sf() as s:
        await save_fund_config(s, "crypto", FundConfigModel(mode="off"), "test")
        await s.commit()
    clock.advance(DAY)
    await led.step()
    assert await _fund_moves(sf) == [] and await _decisions(sf, "fund_rebalance") == []


async def _drawdown(sf, dd: float) -> None:
    async with sf() as s:
        fs = await s.get(FundState, "crypto")
        nav = 10_000.0
        fs.peak_nav = nav / (1 - dd)
        fs.last_net_contributed = nav  # the books are funded: no flow since
        await s.commit()


async def test_brake_shrinks_new_entries_only_and_recovers_slowly(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _drawdown(sf, 0.07)
    clock.advance(3601)
    await set_crypto(sf, "BTC/USD", 50_000.0, clock())
    await led.step()
    async with sf() as s:
        fs = await s.get(FundState, "crypto")
        assert fs.brake_level == 1 and fs.risk_mult == 0.75
    (d,) = await _decisions(sf, "fund_brake")
    assert "cut to 75%" in d.final["reason_text"] and "Selling is never limited" in d.final["reason_text"]
    async with sf() as s:
        s.add(PaperOrder(idempotency_key="e1", book_id="trading:crypto", symbol="BTC/USD", side="buy",
                         purpose="entry", notional=400.0, reduce_only=False, status="pending", created_by="test",
                         created_at=clock(), conditions={}))
        await s.commit()
    await led.step()
    async with sf() as s:
        o = (await s.execute(select(PaperOrder).where(PaperOrder.idempotency_key == "e1"))).scalars().one()
        assert o.status == "filled", o.status_reason
        assert o.risk["fund_brake"]["asked_notional"] == 400.0
        f = (await s.execute(select(PaperFill).where(PaperFill.order_id == o.id))).scalars().one()
        assert f.notional <= 300.0 * 1.005  # 75% of 400, plus the simulated spread
        # an exit is never braked
        s.add(PaperOrder(idempotency_key="x1", book_id="trading:crypto", symbol="BTC/USD", side="sell",
                         purpose="exit_manual", qty=f.qty, reduce_only=True, status="pending", created_by="test",
                         created_at=clock(), conditions={}))
        await s.commit()
    await led.step()
    async with sf() as s:
        x = (await s.execute(select(PaperOrder).where(PaperOrder.idempotency_key == "x1"))).scalars().one()
        assert "fund_brake" not in (x.risk or {})
    # recovered at once, but the brake waits RECOVER_WAIT_S before stepping back up
    await _drawdown(sf, 0.0)
    clock.advance(3601)
    await set_crypto(sf, "BTC/USD", 50_000.0, clock())
    await led.step()
    async with sf() as s:
        assert (await s.get(FundState, "crypto")).risk_mult == 0.75
    clock.advance(policy.RECOVER_WAIT_S)
    await set_crypto(sf, "BTC/USD", 50_000.0, clock())
    await led.step()
    async with sf() as s:
        assert (await s.get(FundState, "crypto")).risk_mult == 1.0


async def test_owner_can_switch_the_brake_off(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _drawdown(sf, 0.09)
    clock.advance(3601)
    await set_crypto(sf, "BTC/USD", 50_000.0, clock())
    await led.step()
    async with sf() as s:
        assert (await s.get(FundState, "crypto")).risk_mult == 0.5
        await save_fund_config(s, "crypto", FundConfigModel(brake="off"), "test")
        await s.commit()
    clock.advance(3601)
    await led.step()
    async with sf() as s:
        assert (await s.get(FundState, "crypto")).risk_mult == 1.0
    assert (await _decisions(sf, "fund_brake"))[-1].plan["by"] == "owner"


# ---------------------------------------------------------------- API
async def test_fund_api_shape_and_settings(cfg, sf, clock):
    import time as _time

    import httpx

    from tests.v2_helpers import ROOT
    from trading_ai.api.app import create_app
    from trading_ai.api.v2 import V2Context
    from trading_ai.desk.budget import Budget
    from trading_ai.risk.limits import load_limits

    clock.t = _time.time()
    led = await _world(cfg, sf, clock)
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    app = create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                      budget_summary=Budget(cfg.desk, sf).summary))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        r = await c.get("/api/v2/fund")
        assert r.status_code == 200, r.text
        body = r.json()
        m = body["markets"]["crypto"]
        assert m["nav"] == pytest.approx(10_000) and m["currency"] == "USD"
        assert {s["key"] for s in m["sleeves"]} == {"investing", "trading"}
        assert m["sharpe"] is None and m["history_note"]  # too little history to be meaningful
        assert m["risk_mult"] == 1.0 and body["mode"] == "paper"
        assert body["consolidated"]["nav"] == pytest.approx(10_000)
        bad = await c.post("/api/v2/fund/crypto/config", headers={"X-Trading-AI": "1"},
                           json={"config": {"mode": "custom"}})
        assert bad.status_code == 422
        no_hdr = await c.post("/api/v2/fund/crypto/config", json={"config": {"mode": "off"}})
        assert no_hdr.status_code in (403, 415)
        ok = await c.post("/api/v2/fund/crypto/config", headers={"X-Trading-AI": "1"},
                          json={"config": {"mode": "custom", "custom_trading_weight": 0.4}})
        assert ok.status_code == 200 and ok.json()["version"] == 1
        clock.advance(86400)
        await led.step()
        feed = (await c.get("/api/v2/fund")).json()["decisions"]
        assert feed and feed[0]["moved"] and feed[0]["text"].startswith("Moved $")

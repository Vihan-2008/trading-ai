"""Automatic asset/symbol selection: pure picking rules, the risk-process allocator, phase-outs,
and the API's preview, automatic setup plan and save-time resolution."""

from __future__ import annotations

import time

import httpx
import pytest
from sqlalchemy import select

from tests.v2_helpers import ROOT, Clock, ledger, set_crypto
from trading_ai.api.app import create_app
from trading_ai.api.v2 import V2Context
from trading_ai.core.db import upsert
from trading_ai.core.models import BookPosition, Decision, Instrument, ModeConfig
from trading_ai.desk.budget import Budget
from trading_ai.modes import auto
from trading_ai.modes.config import InvestingConfig, TradingConfig, parse_config
from trading_ai.modes.investing import rebalance_check
from trading_ai.modes.requests import request_setup
from trading_ai.risk.auto_allocator import AutoAllocator
from trading_ai.risk.limits import load_limits

H = {"X-Trading-AI": "1"}
LIMITS = load_limits(ROOT / "config" / "risk_limits.yaml")[0]


def C(sym: str, dv: float, price: float = 100.0, vol: float | None = None) -> auto.Candidate:
    return auto.Candidate(sym, dv, price, 0.0005, vol)


# ---------------------------------------------------------------------- pure rules
def test_weights_sum_to_one_and_respect_the_cap():
    w = auto.weights_for([C("A/USD", 9e9), C("B/USD", 1e8), C("C/USD", 1e8)], cap=0.5)
    assert sum(w.values()) == pytest.approx(1.0, abs=1e-9)
    assert max(w.values()) <= 0.5 + 1e-4
    assert w["B/USD"] == pytest.approx(w["C/USD"], abs=1e-4)


def test_steadier_assets_get_more_weight():
    w = auto.weights_for([C("CALM/USD", 1e9, vol=0.3), C("WILD/USD", 1e9, vol=0.9)], cap=1.0)
    assert w["CALM/USD"] > 2 * w["WILD/USD"]


def test_rank_drops_stablecoins_fiat_wrapped_and_ineligible():
    cands = [C("BTC/USD", 5e9), C("USDT/USD", 9e9, price=1.0), C("EUR/USD", 8e9, price=1.08),
             C("WBTC/USD", 2e9), C("ODD/USD", 3e9, price=1.0), C("ETH/USD", 3e9), C("TINY/USD", 1e3)]
    ranked = auto.rank(cands, "crypto", lambda c: c.daily_value >= 1e6)
    assert [c.symbol for c in ranked] == ["BTC/USD", "ETH/USD"]


def test_a_one_day_volume_spike_does_not_beat_a_month_of_history():
    btc = auto.Candidate("BTC/USD", 1e9, 60_000, 0.0002, 0.5, avg_value=1.2e9)
    eth = auto.Candidate("ETH/USD", 5e8, 3_000, 0.0002, 0.7, avg_value=6e8)
    spike = auto.Candidate("ZEC/USD", 2e9, 500, 0.0005, None, avg_value=None)  # huge day, no history
    calm = auto.Candidate("SOL/USD", 1e8, 150, 0.0003, 0.8, avg_value=3e8)
    ranked = auto.rank([btc, eth, spike, calm], "crypto", lambda c: True)
    assert [c.symbol for c in ranked] == ["BTC/USD", "ETH/USD", "SOL/USD"]


def test_cash_like_funds_and_new_listings_are_not_picked():
    old = {float(d): 0.01 * ((d % 7) - 3) for d in range(40)}
    liquid = auto.Candidate("NSE:LIQUIDBEES", 5e9, 1000, None, 0.004, avg_value=5e9, returns=old)
    bank = auto.Candidate("NSE:HDFCBANK", 2e10, 900, None, 0.24, avg_value=2e10, returns=old)
    ipo = auto.Candidate("NSE:NEWIPO", 3e10, 400, None, None, avg_value=None)
    assert [c.symbol for c in auto.rank([liquid, bank, ipo], "in", lambda c: True)] == ["NSE:HDFCBANK"]


def test_stocks_are_spread_across_names_that_do_not_move_together():
    a = {float(d): 0.01 * ((d * 7) % 11 - 5) for d in range(60)}
    b = {float(d): 0.01 * ((d * 5) % 13 - 6) for d in range(60)}
    twin = dict(a)  # moves exactly with A
    cands = [auto.Candidate("NSE:A", 4e10, 100, None, 0.25, avg_value=4e10, returns=a),
             auto.Candidate("NSE:TWIN", 3.9e10, 100, None, 0.25, avg_value=3.9e10, returns=twin),
             auto.Candidate("NSE:B", 2.5e10, 100, None, 0.25, avg_value=2.5e10, returns=b)]
    cfg = InvestingConfig(allocation="auto", auto={"count": 2}, cash_reserve_pct=0.0)
    prop = auto.propose_investing(cfg, "in", auto.rank(cands, "in", lambda c: True), set(), 1.0)
    assert prop is not None and set(prop.symbols) == {"NSE:A", "NSE:B"}
    crypto = auto.propose_investing(cfg, "crypto", auto.rank(
        [auto.Candidate(c.symbol.replace("NSE:", "") + "/USD", c.daily_value, 100, 0.0002, c.vol, c.avg_value, c.returns)
         for c in cands], "crypto", lambda c: True), set(), 1.0)
    assert crypto is not None and set(crypto.symbols) == {"A/USD", "TWIN/USD"}  # crypto: size and steadiness only


def test_held_asset_is_kept_while_in_the_top_2n_then_phased_out():
    ranked = [C(f"A{i}/USD", 1e10 / (i + 1)) for i in range(10)]
    cfg = InvestingConfig(allocation="auto", assets=[{"symbol": "A4/USD", "weight": 1.0}], auto={"count": 3})
    prop = auto.propose_investing(cfg, "crypto", ranked, {"A4/USD"}, 0.6)
    assert prop is not None and "A4/USD" in prop.symbols and len(prop.symbols) == 3  # rank 5 <= 2n = 6
    cfg2 = InvestingConfig(allocation="auto", assets=[{"symbol": "A8/USD", "weight": 1.0}], auto={"count": 3})
    prop2 = auto.propose_investing(cfg2, "crypto", ranked, {"A8/USD"}, 0.6)
    assert prop2 is not None and prop2.symbols == ["A0/USD", "A1/USD", "A2/USD"] and prop2.phase_out == ["A8/USD"]
    new = auto.apply_investing(cfg2, prop2)
    assert sum(a.weight for a in new.assets) == pytest.approx(1.0) and new.phase_out == ["A8/USD"]


def test_too_few_eligible_assets_for_the_per_asset_limit_gives_no_proposal():
    cfg = InvestingConfig(allocation="auto")
    assert auto.propose_investing(cfg, "crypto", [C("BTC/USD", 5e9)], set(), 0.6) is None


def test_rebalance_sells_a_phased_out_asset_even_below_the_drift_threshold():
    cfg = InvestingConfig(allocation="auto", assets=[{"symbol": "BTC/USD", "weight": 0.5},
                                                      {"symbol": "ETH/USD", "weight": 0.5}],
                          phase_out=["OLD/USD"])
    plan = rebalance_check(cfg, 50.0, {"BTC/USD": 480.0, "ETH/USD": 480.0, "OLD/USD": 40.0}, False, 1e9, 5.0)
    sells = [leg for leg in plan.legs if leg.side == "sell"]
    assert [leg.symbol for leg in sells] == ["OLD/USD"] and sells[0].notional == pytest.approx(40.0)


def test_custom_configs_still_need_assets_and_old_configs_stay_custom():
    with pytest.raises(ValueError):
        InvestingConfig(assets=[])
    with pytest.raises(ValueError):
        TradingConfig(symbols=[])
    assert InvestingConfig(assets=[{"symbol": "BTC/USD", "weight": 1.0}]).allocation == "custom"
    assert TradingConfig(symbols=["BTC/USD"]).symbols_mode == "custom"


# ---------------------------------------------------------------------- allocator (risk process)
async def _market(sf, now: float) -> None:
    for sym, mid in (("BTC/USD", 60_000), ("ETH/USD", 3_000), ("SOL/USD", 150), ("XRP/USD", 0.6)):
        await set_crypto(sf, sym, mid, now)
    async with sf() as s:  # different traded values, plus a stablecoin that must never be picked
        rows = [("BTC/USD", 2e9, 60_000), ("ETH/USD", 1e9, 3_000), ("SOL/USD", 4e8, 150), ("XRP/USD", 1e8, 0.6),
                ("USDT/USD", 5e9, 1.0)]
        await upsert(s, Instrument, [{"symbol": sym, "market": "crypto", "currency": "USD", "source_id": sym,
                                      "lot_size": 0.0, "active": True, "updated_at": now,
                                      "liquidity": {"daily_value": dv, "price": px, "spread_pct": 0.0003}}
                                     for sym, dv, px in rows], ["symbol"], ["liquidity", "updated_at"])
        await s.commit()


async def _latest(sf, book_id: str):
    async with sf() as s:
        row = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == book_id)
                               .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
    return row


async def test_allocator_fills_an_empty_auto_book_then_waits_for_the_refresh(cfg, sf):
    clock = Clock(time.time())
    await _market(sf, clock())
    async with sf() as s:
        await request_setup(s, "a1", [
            {"book_id": "investing:crypto", "capital": 1000, "config": InvestingConfig(allocation="auto")},
            {"book_id": "trading:crypto", "capital": 500, "config": TradingConfig(symbols_mode="auto")}])
        await s.commit()
    await ledger(cfg, sf, clock).step()
    alloc = AutoAllocator(sf, LIMITS, clock=clock)
    res = await alloc.step()
    assert res == {"investing:crypto": "updated", "trading:crypto": "updated"}
    inv = parse_config((await _latest(sf, "investing:crypto")).config)
    assert isinstance(inv, InvestingConfig)
    assert [a.symbol for a in inv.assets] == ["BTC/USD", "ETH/USD", "SOL/USD"]
    assert sum(a.weight for a in inv.assets) == pytest.approx(1.0)
    assert max(a.weight for a in inv.assets) * (1 - inv.cash_reserve_pct) <= 0.6 + 1e-9
    assert (await _latest(sf, "investing:crypto")).created_by == "auto"
    trd = parse_config((await _latest(sf, "trading:crypto")).config)
    assert isinstance(trd, TradingConfig) and trd.symbols == ["BTC/USD", "ETH/USD", "SOL/USD"]
    async with sf() as s:
        decs = list((await s.execute(select(Decision).where(Decision.kind == "auto_select"))).scalars())
    assert len(decs) == 2 and all(d.action == "update" and d.cost_usd == 0 for d in decs)
    clock.advance(86_400)
    assert await alloc.step() == {}  # not due until the monthly refresh
    clock.advance(31 * 86_400)
    assert await alloc.step() == {"investing:crypto": "checked", "trading:crypto": "checked"}


async def test_allocator_leaves_custom_books_alone(cfg, sf):
    clock = Clock(time.time())
    await _market(sf, clock())
    custom = InvestingConfig(assets=[{"symbol": "BTC/USD", "weight": 1.0}], cash_reserve_pct=0.5)
    async with sf() as s:
        await request_setup(s, "c1", [{"book_id": "investing:crypto", "capital": 100, "config": custom}])
        await s.commit()
    assert await AutoAllocator(sf, LIMITS, clock=clock).step() == {}


async def test_allocator_phases_out_a_held_asset_that_dropped_out(cfg, sf):
    clock = Clock(time.time())
    await _market(sf, clock())
    start = InvestingConfig(allocation="auto", auto={"count": 2},
                            assets=[{"symbol": "BTC/USD", "weight": 0.5}, {"symbol": "XRP/USD", "weight": 0.5}])
    async with sf() as s:
        await request_setup(s, "p1", [{"book_id": "investing:crypto", "capital": 1000, "config": start}])
        await s.commit()
    await ledger(cfg, sf, clock).step()
    async with sf() as s:
        s.add(BookPosition(book_id="investing:crypto", symbol="XRP/USD", qty=100.0, avg_price=0.6,
                           updated_at=clock()))
        await s.commit()
    await AutoAllocator(sf, LIMITS, clock=clock).step()
    inv = parse_config((await _latest(sf, "investing:crypto")).config)
    assert isinstance(inv, InvestingConfig)
    # held XRP ranks 4th, still inside the top 2n = 4, so it is kept (no needless sale)
    assert set(a.symbol for a in inv.assets) == {"BTC/USD", "XRP/USD"}
    tighter = inv.model_copy(update={"auto": inv.auto.model_copy(update={"count": 1})})
    prop = auto.propose_investing(tighter, "crypto", auto.rank(
        [C("BTC/USD", 2e9), C("ETH/USD", 1e9), C("SOL/USD", 4e8), C("XRP/USD", 1e8)], "crypto", lambda c: True),
        {"XRP/USD"}, 1.0)
    assert prop is not None and prop.symbols == ["BTC/USD"] and prop.phase_out == ["XRP/USD"]


# ---------------------------------------------------------------------- API
def _app(cfg, sf):
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                       budget_summary=Budget(cfg.desk, sf).summary))


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def test_api_preview_plan_and_setup_resolve_automatic_books(cfg, sf):
    clock = Clock(time.time())
    await _market(sf, clock())
    async with _client(_app(cfg, sf)) as c:
        pv = (await c.get("/api/v2/auto-pick", params={"mode": "investing", "market": "crypto"})).json()
        assert pv["available"] and pv["symbols"] == ["BTC/USD", "ETH/USD", "SOL/USD"]
        none = (await c.get("/api/v2/auto-pick", params={"mode": "investing", "market": "in"})).json()
        assert none["available"] is False
        plan = (await c.get("/api/v2/auto-plan", params={"usd": 20})).json()
        assert [b["book_id"] for b in plan["books"]] == ["investing:crypto"]  # no trading strategy passed
        assert plan["books"][0]["capital"] == pytest.approx(20)
        assert any("Trading is off" in n for n in plan["notes"])
        r = await c.post("/api/v2/setup", headers=H, json={
            "books": [{k: b[k] for k in ("mode", "market", "capital", "config")} for b in plan["books"]],
            "assign_legacy_to": plan["assign_legacy_to"]})
        assert r.status_code == 200, r.text
        # an automatic book saved with an empty list is filled in at save time
        r = await c.post("/api/v2/books/investing:crypto/config", headers=H,
                         json={"config": {"allocation": "auto", "assets": [], "auto": {"count": 2}}})
        assert r.status_code == 200, r.text
    inv = parse_config((await _latest(sf, "investing:crypto")).config)
    assert isinstance(inv, InvestingConfig) and [a.symbol for a in inv.assets] == ["BTC/USD", "ETH/USD"]


async def test_universe_refresh_runs_in_the_background_once_at_a_time(cfg, sf):
    import asyncio

    from trading_ai.marketdata.service import MarketDataService

    svc = MarketDataService(cfg, sf, client=object())  # type: ignore[arg-type]
    started = []
    release = asyncio.Event()

    async def slow(now: float) -> int:
        started.append(now)
        await release.wait()
        return 1

    svc.maybe_refresh_universe = slow  # type: ignore[method-assign]
    svc.start_universe_refresh(100.0)  # returns at once: the price poll is not blocked
    svc.start_universe_refresh(101.0)  # already running: not started twice
    await asyncio.sleep(0)
    assert started == [100.0]
    release.set()
    await svc._universe_task  # type: ignore[misc]
    svc.start_universe_refresh(102.0)  # within the retry window after a start: no new run
    assert len(started) == 1

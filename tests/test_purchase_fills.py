"""Investing purchases must get a real chance to fill: stock sessions and NSE's evening closing prices.

Regression for the live India book (Nov 2026): a Friday-night purchase expired on Saturday, and a
Monday 11:01 purchase whose desk expiry was 6 h expired at 17:01, before the bhavcopy (~19:00 IST).
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from tests.test_desk import build
from tests.v2_helpers import Clock, investing_cfg, ledger, set_quote, setup_books, trading_cfg
from trading_ai.core.db import upsert
from trading_ai.core.models import Decision, Heartbeat, PaperFill, PaperOrder
from trading_ai.desk.grokbot import GrokBotProvider
from trading_ai.markets.catalog import fill_window_end
from trading_ai.modes import auto
from trading_ai.modes.config import InvestingConfig, Schedule

IST, ET = ZoneInfo("Asia/Kolkata"), ZoneInfo("America/New_York")


def at(tz: ZoneInfo, y: int, mo: int, d: int, h: int, mi: int = 0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


def test_fill_window_covers_two_sessions_in_each_market():
    # NSE: first close Monday 16 Nov, second Tuesday 17 Nov -> noon Wednesday (bhavcopy arrives ~19:00)
    assert fill_window_end("in", at(IST, 2026, 11, 13, 21, 15)) == at(IST, 2026, 11, 18, 12)
    assert fill_window_end("in", at(IST, 2026, 11, 16, 11, 1)) == at(IST, 2026, 11, 18, 12)
    # US: an order placed Friday evening must outlive Monday's (and Tuesday's) session
    assert fill_window_end("us", at(ET, 2026, 11, 13, 18)) == at(ET, 2026, 11, 17, 16)
    assert fill_window_end("us", at(ET, 2026, 11, 16, 11)) == at(ET, 2026, 11, 17, 16)
    assert fill_window_end("crypto", at(ET, 2026, 11, 13, 18)) is None  # 24/7: no minimum


async def _india(sf, clock, **cfg_kw):
    await setup_books(sf, [{"book_id": "investing:in", "capital": 10_000, "config": investing_cfg(
        {"NSE:RELIANCE": 0.5, "NSE:GOLDBEES": 0.5}, start_immediately=True, ai_review="off", **cfg_kw)}])
    friday_close = at(IST, 2026, 11, 13, 15, 30)
    for sym, px in (("NSE:RELIANCE", 1377.5), ("NSE:GOLDBEES", 102.2)):
        await set_quote(sf, sym, "in", px, friday_close, kind="official_close", session_date="2026-11-13",
                        lot=1.0, daily_value=5e9)


async def _publish_close(sf, day: str, ts: float) -> None:
    for sym, px in (("NSE:RELIANCE", 1380.0), ("NSE:GOLDBEES", 103.0)):
        await set_quote(sf, sym, "in", px, ts, kind="official_close", session_date=day, lot=1.0, daily_value=5e9)


async def _orders(sf) -> list[PaperOrder]:
    async with sf() as s:
        return list((await s.execute(select(PaperOrder).order_by(PaperOrder.id))).scalars())


async def test_friday_night_india_purchase_fills_at_monday_close(cfg, sf):
    clock = Clock(at(IST, 2026, 11, 13, 21, 15))
    await _india(sf, clock)
    led = ledger(cfg, sf, clock)
    await led.step()
    _, sched = build(cfg, sf, clock, None)
    await sched.scan()
    await sched.work()
    await led.step()
    orders = await _orders(sf)
    assert len(orders) == 2 and all(o.status == "pending" for o in orders)
    assert all("2026-11-16 session" in (o.status_reason or "") for o in orders)
    clock.t = at(IST, 2026, 11, 14, 21, 30)  # the old 24 h expiry: must still be waiting
    await led.step()
    assert all(o.status == "pending" for o in await _orders(sf))
    clock.t = at(IST, 2026, 11, 16, 11, 5)  # Monday's weekly purchase is due, but the book is busy
    res = await sched.scan()
    assert "waits for this book's open orders" in res["investing:in"]["waiting"]
    clock.t = at(IST, 2026, 11, 16, 19, 0)  # Monday's bhavcopy
    await _publish_close(sf, "2026-11-16", at(IST, 2026, 11, 16, 15, 30))
    await led.step()
    async with sf() as s:
        fills = list((await s.execute(select(PaperFill))).scalars())
    assert {f.symbol for f in fills} == {"NSE:RELIANCE", "NSE:GOLDBEES"}
    assert all(f.price_source == "nse_official_close:2026-11-16" for f in fills)
    assert all(f.qty == int(f.qty) for f in fills)  # whole shares


async def test_purchase_that_bought_nothing_is_retried_once_a_day(cfg, sf):
    """Bhavcopy outage past the fill window: the orders expire, and the purchase is tried again the
    next day instead of leaving the cash idle until the next period."""
    clock = Clock(at(IST, 2026, 11, 13, 21, 15))
    await _india(sf, clock, purchase=Schedule(cadence="none"))
    led = ledger(cfg, sf, clock)
    await led.step()
    _, sched = build(cfg, sf, clock, None)
    await sched.scan()
    await sched.work()
    await led.step()
    clock.t = at(IST, 2026, 11, 18, 12, 5)  # window over, no new closing prices ever arrived
    await led.step()
    assert {o.status for o in await _orders(sf)} == {"expired"}
    await sched.scan()
    await sched.work()
    await led.step()
    async with sf() as s:
        keys = list((await s.execute(select(Decision.event_key).where(
            Decision.kind == "scheduled_purchase").order_by(Decision.id))).scalars())
    assert keys[-1].endswith(":purchase:initial:retry1")
    await sched.scan()  # the retry's orders are pending: no second retry
    async with sf() as s:
        n = len(list((await s.execute(select(Decision.id).where(Decision.kind == "scheduled_purchase"))).scalars()))
    assert n == 2
    await _publish_close(sf, "2026-11-18", at(IST, 2026, 11, 18, 15, 30))
    clock.t = at(IST, 2026, 11, 18, 19, 0)
    await led.step()
    async with sf() as s:
        assert len(list((await s.execute(select(PaperFill))).scalars())) == 2


async def test_refused_orders_are_not_retried(cfg, sf):
    """One share costs more than the book: retrying changes nothing, so no retry is made."""
    clock = Clock(at(IST, 2026, 11, 13, 21, 15))
    await setup_books(sf, [{"book_id": "investing:in", "capital": 3_000, "config": investing_cfg(
        {"NSE:MRF": 1.0}, start_immediately=True, ai_review="off", purchase=Schedule(cadence="none"))}])
    await set_quote(sf, "NSE:MRF", "in", 140_000.0, at(IST, 2026, 11, 13, 15, 30), kind="official_close",
                    session_date="2026-11-13", lot=1.0, daily_value=5e9)
    led = ledger(cfg, sf, clock)
    await led.step()
    _, sched = build(cfg, sf, clock, None)
    await sched.scan()
    await sched.work()
    await led.step()
    clock.t = at(IST, 2026, 11, 16, 19, 0)
    await set_quote(sf, "NSE:MRF", "in", 140_500.0, at(IST, 2026, 11, 16, 15, 30), kind="official_close",
                    session_date="2026-11-16", lot=1.0, daily_value=5e9)
    await led.step()
    assert {o.status for o in await _orders(sf)} == {"rejected"}
    clock.t = at(IST, 2026, 11, 17, 19, 0)
    await sched.scan()
    async with sf() as s:
        n = len(list((await s.execute(select(Decision.id).where(Decision.kind == "scheduled_purchase"))).scalars()))
    assert n == 1


async def test_us_books_without_data_say_why(cfg, sf):
    clock = Clock(at(ET, 2026, 11, 16, 11))
    await setup_books(sf, [
        {"book_id": "investing:us", "capital": 1000, "config": InvestingConfig(allocation="auto")},
        {"book_id": "trading:us", "capital": 1000, "config": trading_cfg([], symbols_mode="auto")}])
    async with sf() as s:
        await upsert(s, Heartbeat, [{"service": "stocks", "ts": clock(), "pid": 1, "status": "ok", "info": {
            "us": {"status": "unavailable", "reason": "TIINGO_API_KEY not set"}}}], ["service"], ["info"])
        await s.commit()
    await ledger(cfg, sf, clock).step()
    _, sched = build(cfg, sf, clock, None)
    res = await sched.scan()
    assert "TIINGO_API_KEY not set" in res["investing:us"]["waiting"]
    assert "TIINGO_API_KEY not set" in res["trading:us"]["blocked"]


def test_auto_pick_skips_shares_the_book_cannot_afford():
    cfg = InvestingConfig(allocation="auto", auto={"count": 3})
    cands = [auto.Candidate("NSE:HAL", 9e9, 4809.0, 0.0005, 0.25),
             auto.Candidate("NSE:RELIANCE", 8e9, 1377.0, 0.0005, 0.25),
             auto.Candidate("NSE:ITC", 7e9, 410.0, 0.0005, 0.25),
             auto.Candidate("NSE:GOLDBEES", 6e9, 102.0, 0.0005, 0.25)]
    ranked = auto.rank(cands, "in", lambda c: True)
    big = auto.propose_investing(cfg, "in", ranked, set(), 0.6, budget=1_000_000)
    assert big is not None and "NSE:HAL" in big.symbols
    small = auto.propose_investing(cfg, "in", ranked, set(), 0.6, budget=9_500)
    assert small is not None and "NSE:HAL" not in small.symbols and len(small.symbols) == 3
    assert any("one share costs more" in e for e in small.explanation)
    held = auto.propose_investing(cfg, "in", ranked, {"NSE:HAL"}, 0.6, budget=9_500)
    assert held is not None and "NSE:HAL" in held.symbols  # already owned: never dropped for its price


def test_grok_bot_weekly_cap_none_means_unlimited_but_zero_means_none(sf):
    unlimited = GrokBotProvider(sf, max_reviews_per_day=24, deadline_trading_s=60, deadline_investing_s=60,
                                max_reviews_per_week=None)
    assert not unlimited._week_full(10_000)
    zero = GrokBotProvider(sf, max_reviews_per_day=24, deadline_trading_s=60, deadline_investing_s=60,
                           max_reviews_per_week=0)
    assert zero._week_full(0)


def test_default_grok_bot_caps_are_24_a_day_without_a_weekly_limit(cfg):
    assert cfg.desk.grok_bot_max_reviews_per_day == 24
    assert cfg.desk.grok_bot_max_reviews_per_week is None


async def test_allocator_repicks_a_small_india_book_whose_target_share_is_unaffordable(cfg, sf):
    """Live shape (Nov 2026): a Rs 10,000 book had HAL (Rs 4,809/share) at a ~Rs 1,245 slice."""
    from tests.test_auto_select import LIMITS, _latest
    from trading_ai.core.models import Decision as D
    from trading_ai.modes.config import parse_config
    from trading_ai.modes.requests import request_setup
    from trading_ai.risk.auto_allocator import AutoAllocator

    clock = Clock(at(IST, 2026, 11, 13, 21, 15))
    rows = (("NSE:HAL", 4809.0, 9e9), ("NSE:RELIANCE", 1377.0, 8e9), ("NSE:ITC", 410.0, 7e9),
            ("NSE:GOLDBEES", 102.0, 6e9))
    for sym, px, dv in rows:
        await set_quote(sf, sym, "in", px, clock(), kind="official_close", session_date="2026-11-13",
                        lot=1.0, daily_value=dv)
    start = InvestingConfig(allocation="auto", auto={"count": 3},
                            assets=[{"symbol": "NSE:HAL", "weight": 0.4}, {"symbol": "NSE:RELIANCE", "weight": 0.3},
                                    {"symbol": "NSE:ITC", "weight": 0.3}])
    async with sf() as s:
        await request_setup(s, "in1", [{"book_id": "investing:in", "capital": 10_000, "config": start}])
        s.add(D(event_key="auto:old", book_id="investing:in", kind="auto_select", status="decided", action="update",
                created_at=clock() - 2 * 86400, decided_at=clock() - 2 * 86400, cost_usd=0.0))
        await s.commit()
    await ledger(cfg, sf, clock).step()
    res = await AutoAllocator(sf, LIMITS, clock=clock).step()
    assert res == {"investing:in": "updated"}  # well before the monthly refresh
    new = parse_config((await _latest(sf, "investing:in")).config)
    assert isinstance(new, InvestingConfig)
    assert "NSE:HAL" not in {a.symbol for a in new.assets} and len(new.assets) == 3


def test_auto_pick_never_lists_a_held_symbol_twice():
    from trading_ai.modes.config import TradingConfig

    ranked = auto.rank([auto.Candidate(s, dv, 100.0, 0.0005, 0.5) for s, dv in
                        (("BTC/USD", 9e9), ("ETH/USD", 8e9), ("SOL/USD", 7e9), ("XRP/USD", 6e9))],
                       "crypto", lambda c: True)
    trd = auto.propose_trading(TradingConfig(symbols_mode="auto", symbols=["BTC/USD", "ETH/USD", "ZEC/USD"]),
                               "crypto", ranked, {"BTC/USD"})
    assert trd is not None and len(trd.symbols) == len(set(trd.symbols)) == 3
    inv = auto.propose_investing(InvestingConfig(allocation="auto", assets=[
        {"symbol": "BTC/USD", "weight": 0.5}, {"symbol": "ETH/USD", "weight": 0.5}]), "crypto", ranked,
        {"BTC/USD"}, 0.6)
    assert inv is not None and len(inv.symbols) == len(set(inv.symbols))

"""Automatic US books need candidates before they can pick anything.

Regression for the live server (Nov 2026): with the Tiingo key set, the US feed said "ok (no US symbols
in any book)" forever, because it only fetched symbols a book already held and the automatic books held
none. The starter universe now gets daily history straight away (any day or hour), is stored all at once,
and only symbols in a book are quoted. No network.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select

from tests.test_stock_feeds import TOKEN_VALUE, _cfg, _no_sleep, _settings
from tests.v2_helpers import Clock, ledger
from trading_ai.core.config import DEFAULT_US_UNIVERSE, AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Instrument, ModeConfig
from trading_ai.marketdata.stocks_service import StocksService
from trading_ai.marketdata.tiingo import TiingoBudget, TiingoClient
from trading_ai.modes.config import InvestingConfig, TradingConfig, parse_config
from trading_ai.modes.requests import request_setup
from trading_ai.risk.auto_allocator import AutoAllocator
from trading_ai.risk.limits import RiskLimits

ET = ZoneInfo("America/New_York")
SEEDS = ["US:SPY", "US:QQQ", "US:TLT", "US:GLD", "US:AAPL", "US:MSFT", "US:NVDA", "US:JPM"]


def _rows(seed: int, n: int = 40) -> list[dict[str, Any]]:
    """Distinct daily series per ticker, traded value far above the $20M/day floor."""
    out: list[dict[str, Any]] = []
    d, i = date(2026, 9, 28), 0  # 40 sessions ending Friday 2026-11-20 (fresh for the allocator's clock)
    while len(out) < n:
        if d.weekday() < 5:
            px = 100.0 + seed * 10 + ((i * (seed + 3)) % 7) - 3
            vol = 1_000_000.0 * (seed + 1)
            out.append({"date": f"{d.isoformat()}T00:00:00.000Z", "open": px, "high": px + 1, "low": px - 1,
                        "close": px, "volume": vol, "adjOpen": px, "adjHigh": px + 1, "adjLow": px - 1,
                        "adjClose": px, "adjVolume": vol, "divCash": 0.0, "splitFactor": 1.0})
            i += 1
        d += timedelta(days=1)
    return out


def handler(log: list[httpx.Request], fail: set[str]) -> Any:
    order = [s.split(":", 1)[1].lower() for s in SEEDS]

    def h(request: httpx.Request) -> httpx.Response:
        log.append(request)
        path = request.url.path
        if path == "/iex/":
            ts = "2026-11-23T10:00:00-05:00"
            return httpx.Response(200, json=[
                {"ticker": t.upper(), "quoteTimestamp": ts, "lastSaleTimestamp": ts, "last": 100.0,
                 "bidPrice": 99.99, "askPrice": 100.01}
                for t in request.url.params["tickers"].split(",")])
        if path.startswith("/iex/"):
            return httpx.Response(200, json=[])
        if path.startswith("/tiingo/daily/") and path.endswith("/prices"):
            t = path.split("/")[3]
            if t in fail:
                return httpx.Response(404)
            return httpx.Response(200, json=_rows(order.index(t)))
        if path.startswith("/tiingo/daily/"):
            t = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"ticker": t.upper(), "name": f"{t.upper()} name",
                                             "exchangeCode": "NYSE ARCA"})
        return httpx.Response(404)

    return h


def service(cfg: AppConfig, sf: SessionFactory, clock: Clock, log: list[httpx.Request], *,
            fail: set[str] | None = None, budget: TiingoBudget | None = None) -> StocksService:
    tiingo = TiingoClient(TOKEN_VALUE, transport=httpx.MockTransport(handler(log, fail or set())),
                          sleep=_no_sleep(), budget=budget or TiingoBudget(clock=clock))
    return StocksService(_cfg(cfg, in_enabled=False, fx_enabled=False, us_universe=list(SEEDS)), sf,
                         _settings(), tiingo=tiingo, clock=clock, sleep=_no_sleep())


def eod_calls(log: list[httpx.Request]) -> list[str]:
    return [r.url.path.split("/")[3] for r in log
            if r.url.path.startswith("/tiingo/daily/") and r.url.path.endswith("/prices")]


async def with_history(sf: SessionFactory) -> int:
    async with sf() as s:
        return sum(1 for liq in (await s.execute(select(Instrument.liquidity))).scalars()
                   if isinstance(liq, dict) and liq.get("daily_value"))


async def latest(sf: SessionFactory, book_id: str) -> Any:
    async with sf() as s:
        row = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == book_id)
                               .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
    return parse_config(row.config)


async def auto_us_books(cfg: AppConfig, sf: SessionFactory, clock: Clock) -> None:
    async with sf() as s:
        await request_setup(s, "u1", [
            {"book_id": "investing:us", "capital": 10_000, "config": InvestingConfig(allocation="auto")},
            {"book_id": "trading:us", "capital": 5_000, "config": TradingConfig(symbols_mode="auto")}])
        await s.commit()
    await ledger(cfg, sf, clock).step()


def test_default_universe_is_plain_and_within_its_cap() -> None:
    assert len(DEFAULT_US_UNIVERSE) == len(set(DEFAULT_US_UNIVERSE)) <= 40
    assert all(s.startswith("US:") and s[3:].isalpha() and s[3:].isupper() for s in DEFAULT_US_UNIVERSE)
    from tests.v2_helpers import ROOT
    from trading_ai.core.config import load_app_config
    # app.yaml mirrors the default
    assert tuple(load_app_config(ROOT / "config" / "app.yaml").markets.us_universe) == DEFAULT_US_UNIVERSE


async def test_saturday_universe_load_lets_auto_us_books_pick_then_quotes_only_picks(
        cfg: AppConfig, sf: SessionFactory, limits: RiskLimits) -> None:
    clock = Clock(datetime(2026, 11, 21, 11, 0, tzinfo=ET).timestamp())  # Saturday: no evening refresh
    await auto_us_books(cfg, sf, clock)
    log: list[httpx.Request] = []
    svc = service(cfg, sf, clock, log, fail={"jpm"})
    try:
        info = await svc.step()
        # one daily-history request per universe symbol, nothing else (no quotes, no metadata)
        assert sorted(eod_calls(log)) == sorted(s[3:].lower() for s in SEEDS)
        assert len(log) == len(SEEDS)
        assert info["us"]["status"] == "degraded" and "JPM" in info["us"]["reason"]  # a bad ticker shows
        assert await with_history(sf) == len(SEEDS) - 1  # stored together, the failure did not block it
        clock.advance(60)
        info = await svc.step()
        assert len(log) == len(SEEDS)  # the failed ticker waits a day; nothing is fetched twice
        assert info["us"]["status"] == "ok"

        res = await AutoAllocator(sf, limits, clock=clock).step()
        assert res == {"investing:us": "updated", "trading:us": "updated"}
        inv = await latest(sf, "investing:us")
        trd = await latest(sf, "trading:us")
        assert isinstance(inv, InvestingConfig) and len(inv.assets) == 6
        assert isinstance(trd, TradingConfig) and len(trd.symbols) == 3
        picked = {a.symbol for a in inv.assets} | set(trd.symbols)
        assert "US:JPM" not in picked

        # Monday, session open: only the picked symbols are quoted, bars only for the trading ones
        clock.t = datetime(2026, 11, 23, 10, 0, tzinfo=ET).timestamp()
        log.clear()
        info = await svc.step()
        quotes = [r for r in log if r.url.path == "/iex/"]
        assert len(quotes) == 1
        assert {"US:" + t.upper() for t in quotes[0].url.params["tickers"].split(",")} == picked
        bars = {r.url.path.split("/")[2] for r in log if r.url.path.startswith("/iex/") and r.url.path != "/iex/"}
        assert {"US:" + t.upper() for t in bars} == set(trd.symbols)
        # new trading symbols get a month of hourly bars at once: the desk needs 60 closed candles
        assert {r.url.params["startDate"] for r in log
                if r.url.path.startswith("/iex/") and r.url.path != "/iex/"} == {"2026-10-24"}
        # history is already in (the evening refresh keeps it current); only the ticker that failed on
        # Saturday is tried again, a day later
        assert eod_calls(log) == ["jpm"]
    finally:
        await svc.close()
    async with sf() as s:
        spy = await s.get(Instrument, sorted(picked)[0])
    assert spy is not None and spy.name and spy.liquidity and spy.liquidity.get("daily_value")


async def test_universe_split_by_the_hourly_budget_is_stored_only_when_complete(
        cfg: AppConfig, sf: SessionFactory) -> None:
    clock = Clock(datetime(2026, 11, 21, 11, 0, tzinfo=ET).timestamp())
    log: list[httpx.Request] = []
    budget = TiingoBudget(per_hour=9, per_day=950, clock=clock)
    svc = service(cfg, sf, clock, log, budget=budget)
    try:
        await svc.step()
        first = len(eod_calls(log))
        assert 0 < first < len(SEEDS)  # stopped while requests were still left for live quotes
        assert budget.remaining()[0] >= 5
        async with sf() as s:
            assert (await s.execute(select(func.count()).select_from(Instrument))).scalar() == 0
        clock.advance(3601)
        await svc.step()
        assert sorted(eod_calls(log)) == sorted(s[3:].lower() for s in SEEDS)  # each symbol once
        assert await with_history(sf) == len(SEEDS)
    finally:
        await svc.close()

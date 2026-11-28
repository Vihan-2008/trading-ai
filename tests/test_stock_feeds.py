"""Read-only stock/FX feeds: Tiingo (US), NSE bhavcopy (India), Frankfurter (USD/INR). No network."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    Candle,
    CorporateAction,
    FxRate,
    Heartbeat,
    Incident,
    Instrument,
    ModeConfig,
    Quote,
)
from trading_ai.core.settings import Settings
from trading_ai.marketdata import fx as fx_mod
from trading_ai.marketdata import nse as nse_mod
from trading_ai.marketdata import tiingo as tiingo_mod
from trading_ai.marketdata.fx import FxClient, FxError
from trading_ai.marketdata.nse import NseClient, NseError, parse_bhavcopy
from trading_ai.marketdata.stocks_service import StocksService, match_split_ratio
from trading_ai.marketdata.tiingo import (
    TiingoBudget,
    TiingoBudgetExhausted,
    TiingoClient,
    TiingoError,
    to_ticker,
)

TOKEN_VALUE = "tk-test-" + "9f8e7d6c5b4a39281706"  # fake; must never leak anywhere


def _ts(s: str) -> float:
    return datetime.fromisoformat(s).timestamp()


def _no_sleep() -> Callable[[float], Any]:
    async def sleep(_s: float) -> None:
        return None

    return sleep


def _cfg(cfg: AppConfig, **markets: Any) -> AppConfig:
    return cfg.model_copy(update={"markets": cfg.markets.model_copy(update=markets)})


def _settings(key: str | None = None) -> Settings:
    return Settings(_env_file=None, tiingo_api_key=key)  # type: ignore[call-arg]


async def _add_config(sf: SessionFactory, book_id: str, config: dict[str, Any], version: int = 1) -> None:
    async with sf() as s:
        s.add(ModeConfig(book_id=book_id, version=version, config=config, config_hash=f"h{version}{book_id}",
                         created_at=0.0, created_by="test"))
        await s.commit()


async def _count(sf: SessionFactory, model: Any, *where: Any) -> int:
    async with sf() as s:
        return int((await s.execute(select(func.count()).select_from(model).where(*where))).scalar() or 0)


# ---------------------------------------------------------------- allowlists and secrets


@pytest.mark.parametrize(
    "check,url",
    [
        (TiingoClient.check_url, "https://evil.example.com/iex/"),
        (TiingoClient.check_url, "http://api.tiingo.com/iex/"),
        (TiingoClient.check_url, "https://api.tiingo.com/tiingo/news"),
        (TiingoClient.check_url, "https://api.tiingo.com/iex/?token=abc"),
        (NseClient.check_url, "https://www.nseindia.com/api/quote-equity"),
        (NseClient.check_url, "https://nsearchives.nseindia.com/content/fo/other.zip"),
        (FxClient.check_url, "https://api.frankfurter.app/v1/latest"),
        (FxClient.check_url, "https://api.frankfurter.dev/v2/latest"),
    ],
)
def test_clients_refuse_other_hosts_and_paths(check: Callable[[httpx.URL], None], url: str) -> None:
    with pytest.raises((TiingoError, NseError, FxError)):
        check(httpx.URL(url))


def test_allowlist_constants() -> None:
    assert tiingo_mod.ALLOWED_HOST == "api.tiingo.com"
    assert nse_mod.ALLOWED_HOST == "nsearchives.nseindia.com"
    assert fx_mod.ALLOWED_HOST == "api.frankfurter.dev"
    assert all(p.startswith("/") for p in (*tiingo_mod.ALLOWED_PATH_PREFIXES, *nse_mod.ALLOWED_PATH_PREFIXES,
                                           *fx_mod.ALLOWED_PATH_PREFIXES))


async def test_tiingo_rejects_path_injection_before_any_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=[])

    client = TiingoClient(TOKEN_VALUE, transport=httpx.MockTransport(handler))
    try:
        for bad in ("../../account", "aapl/../x", "a b", ""):
            with pytest.raises(TiingoError):
                await client.eod_prices(bad, "2026-01-01")
        with pytest.raises(TiingoError):
            await client._get("/api/test")
    finally:
        await client.close()
    assert calls == []
    assert to_ticker("US:BRK.B") == "brk-b"


async def test_tiingo_key_only_in_header_never_in_errors_or_urls() -> None:
    seen: list[httpx.Request] = []
    mode = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        mode["n"] += 1
        if mode["n"] == 1:
            # a transport error whose message contains the request headers (worst case)
            raise httpx.ConnectError(f"boom {dict(request.headers)}", request=request)
        if mode["n"] <= 3:
            return httpx.Response(503, text=f"echo {request.headers.get('authorization')}")
        return httpx.Response(403, text=f"bad token {request.headers.get('authorization')}")

    client = TiingoClient(TOKEN_VALUE, transport=httpx.MockTransport(handler), sleep=_no_sleep())
    errors: list[BaseException] = []
    try:
        for _ in range(2):
            try:
                await client.iex_quotes(["US:AAPL"])
            except TiingoError as e:
                errors.append(e)
    finally:
        await client.close()

    assert len(errors) == 2
    for e in errors:
        assert TOKEN_VALUE not in str(e) and TOKEN_VALUE not in repr(e)
        assert e.__cause__ is None and (e.__context__ is None or e.__suppress_context__)
    assert TOKEN_VALUE not in repr(client)
    for r in seen:
        assert TOKEN_VALUE not in str(r.url)
        assert r.headers["authorization"] == f"Token {TOKEN_VALUE}"
        assert r.method == "GET"


async def test_tiingo_budget_exhaustion_stops_calls() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=[])

    clock = {"t": 1_000_000.0}
    budget = TiingoBudget(per_hour=2, per_day=950, clock=lambda: clock["t"])
    client = TiingoClient(TOKEN_VALUE, transport=httpx.MockTransport(handler), budget=budget)
    try:
        await client.iex_quotes(["aapl"])
        await client.iex_quotes(["aapl"])
        with pytest.raises(TiingoBudgetExhausted):
            await client.iex_quotes(["aapl"])
        assert calls["n"] == 2
        clock["t"] += 3601  # the rolling hour has passed
        await client.iex_quotes(["aapl"])
        assert calls["n"] == 3
    finally:
        await client.close()
    day_budget = TiingoBudget(per_hour=100, per_day=1, clock=lambda: 5.0)
    day_budget.spend()
    with pytest.raises(TiingoBudgetExhausted, match="daily"):
        day_budget.spend()


# ---------------------------------------------------------------- Tiingo fixtures

AAPL_QUOTE_TS = "2026-11-12T14:59:58.123456789-05:00"
MSFT_SALE_TS = "2026-11-12T14:58:01.5-05:00"


def _eod_rows() -> list[dict[str, Any]]:
    rows = []
    for i in range(25):
        d = date(2026, 10, 9 + i) if 9 + i <= 31 else date(2026, 11, i - 22)
        raw = 200.0 + i
        rows.append({
            "date": f"{d.isoformat()}T00:00:00.000Z", "open": raw, "high": raw + 2, "low": raw - 2,
            "close": raw + 1, "volume": 1000 + i,
            "adjOpen": raw / 2, "adjHigh": (raw + 2) / 2, "adjLow": (raw - 2) / 2, "adjClose": (raw + 1) / 2,
            "adjVolume": (1000 + i) * 2, "divCash": 0.0, "splitFactor": 1.0,
        })
    rows[-1]["date"] = "2026-11-12T00:00:00.000Z"
    rows[10]["splitFactor"] = 2.0
    rows[15]["divCash"] = 0.26
    return rows


def tiingo_handler(log: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        assert request.headers["authorization"] == f"Token {TOKEN_VALUE}"
        path = request.url.path
        if path == "/iex/":
            return httpx.Response(200, json=[
                {"ticker": "AAPL", "timestamp": "2026-11-12T14:59:59-05:00", "quoteTimestamp": AAPL_QUOTE_TS,
                 "lastSaleTimestamp": "2026-11-12T14:59:50-05:00", "last": 230.1, "tngoLast": 230.1,
                 "bidPrice": 230.0, "askPrice": 230.2, "bidSize": 100, "askSize": 200, "prevClose": 229.0,
                 "volume": 12345, "open": 228.0, "high": 231.0, "low": 227.5, "mid": 230.1},
                {"ticker": "MSFT", "timestamp": "2026-11-12T14:59:59-05:00", "quoteTimestamp": None,
                 "lastSaleTimestamp": MSFT_SALE_TS, "last": 410.5, "tngoLast": 410.5, "bidPrice": None,
                 "askPrice": None, "volume": 999},
                {"ticker": "ZZZZ", "last": None},  # unknown + no price: ignored
            ])
        if path == "/iex/aapl/prices":
            return httpx.Response(200, json=[
                {"date": "2026-11-12T12:30:00.000Z", "open": 1, "high": 2, "low": 0.5, "close": 1.5},
                {"date": "2026-11-12T13:30:00.000Z", "open": 1.5, "high": 2, "low": 1, "close": 1.8, "volume": 7},
                {"date": "2026-11-12T19:30:00.000Z", "open": 1.8, "high": 2, "low": 1, "close": 1.9},  # forming
                {"date": "2026-11-12T14:30:00.000Z", "open": -1, "high": 2, "low": 1, "close": 1.9},  # invalid
            ])
        if path.startswith("/tiingo/daily/") and path.endswith("/prices"):
            return httpx.Response(200, json=_eod_rows())
        if path.startswith("/tiingo/daily/"):
            t = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"ticker": t.upper(), "name": f"{t.upper()} Inc",
                                             "exchangeCode": "NASDAQ", "startDate": "1980-12-12",
                                             "endDate": "2026-11-12", "description": "x"})
        return httpx.Response(404)

    return handler


async def _us_service(cfg: AppConfig, sf: SessionFactory, now: float, log: list[httpx.Request]) -> StocksService:
    tiingo = TiingoClient(TOKEN_VALUE, transport=httpx.MockTransport(tiingo_handler(log)), sleep=_no_sleep())
    # no starter universe here: these tests count the requests made for the books' own symbols
    return StocksService(_cfg(cfg, in_enabled=False, fx_enabled=False, us_universe=[]), sf, _settings(),
                         tiingo=tiingo, clock=lambda: now, sleep=_no_sleep())


async def test_iex_quotes_use_payload_timestamps_and_bars_drop_forming(cfg: AppConfig, sf: SessionFactory) -> None:
    await _add_config(sf, "trading:us", {"kind": "trading", "timeframe": "1h", "symbols": ["US:AAPL"]})
    await _add_config(sf, "investing:us", {"kind": "investing", "assets": [
        {"symbol": "US:MSFT", "weight": 0.5}, {"symbol": "US:AAPL", "weight": 0.5}]})
    now = _ts("2026-11-12T15:00:00-05:00")  # Thursday, session open
    log: list[httpx.Request] = []
    svc = await _us_service(cfg, sf, now, log)
    try:
        info = await svc.step()
    finally:
        await svc.close()

    assert info["us"]["status"] == "ok", info["us"]
    assert info["us"]["symbols"] == 2
    async with sf() as s:
        aapl = await s.get(Quote, "US:AAPL")
        msft = await s.get(Quote, "US:MSFT")
        inst = await s.get(Instrument, "US:AAPL")
        bars = list((await s.execute(select(Candle).where(Candle.symbol == "US:AAPL", Candle.interval_min == 60)
                                     .order_by(Candle.ts))).scalars())
    assert aapl is not None and msft is not None
    assert aapl.kind == "iex_quote" and aapl.bid == 230.0 and aapl.ask == 230.2 and aapl.last == 230.1
    assert aapl.ts == pytest.approx(_ts("2026-11-12T14:59:58.123456-05:00"))
    assert aapl.ts != now and aapl.received_at == now and aapl.source == "tiingo_iex"
    assert aapl.session_date == "2026-11-12"
    assert msft.kind == "iex_last" and msft.bid is None and msft.ask is None and msft.last == 410.5
    assert msft.ts == pytest.approx(_ts(MSFT_SALE_TS))
    assert inst is not None and inst.name == "AAPL Inc" and inst.lot_size == 0 and inst.market == "us"
    # daily history arrives at once (not at the evening refresh), so the symbol is rankable straight away
    assert inst.liquidity is not None and inst.liquidity["exchange"] == "NASDAQ"
    assert inst.liquidity["daily_value"] > 0 and inst.liquidity["as_of"] == "2026-11-12"
    # bar ts = Tiingo `date` (bar open); the still-forming 19:30Z bar and the invalid bar are dropped
    assert [b.ts for b in bars] == [_ts("2026-11-12T12:30:00+00:00"), _ts("2026-11-12T13:30:00+00:00")]
    assert bars[1].volume == 7 and bars[0].volume == 0
    assert not any(r.url.path.endswith("/msft/prices") and "/iex/" in r.url.path for r in log)  # MSFT not traded


async def test_eod_adjusted_candles_liquidity_and_corporate_actions(cfg: AppConfig, sf: SessionFactory) -> None:
    await _add_config(sf, "investing:us", {"kind": "investing", "assets": [{"symbol": "US:AAPL", "weight": 1.0}]})
    now = _ts("2026-11-12T18:30:00-05:00")  # after close, EOD ready
    log: list[httpx.Request] = []
    svc = await _us_service(cfg, sf, now, log)
    try:
        await svc.step()
        await svc.step()  # nothing new is due: today's bar is in
    finally:
        await svc.close()

    paths = [r.url.path for r in log]
    assert paths.count("/tiingo/daily/aapl/prices") == 1
    assert paths.count("/iex/") == 1  # one final quote poll after the close
    rows = _eod_rows()
    async with sf() as s:
        candles = list((await s.execute(select(Candle).where(Candle.symbol == "US:AAPL", Candle.interval_min == 1440)
                                        .order_by(Candle.ts))).scalars())
        inst = await s.get(Instrument, "US:AAPL")
        actions = list((await s.execute(select(CorporateAction).order_by(CorporateAction.kind))).scalars())
    assert len(candles) == 25
    last = candles[-1]
    assert last.ts == _ts("2026-11-12T09:30:00-05:00")
    assert last.close == rows[-1]["adjClose"] and last.open == rows[-1]["adjOpen"]
    assert last.volume == rows[-1]["adjVolume"]
    recent = rows[-20:]
    assert inst is not None and inst.liquidity is not None
    assert inst.liquidity["daily_value"] == pytest.approx(sum(r["close"] * r["volume"] for r in recent) / 20)
    assert inst.liquidity["price"] == rows[-1]["close"] and inst.liquidity["as_of"] == "2026-11-12"
    assert inst.liquidity["exchange"] == "NASDAQ"  # metadata kept
    assert [(a.kind, a.value, a.currency, a.ex_date) for a in actions] == [
        ("dividend", 0.26, "USD", rows[15]["date"][:10]),
        ("split", 2.0, "USD", rows[10]["date"][:10]),
    ]


async def test_no_tiingo_key_writes_nothing_and_beats_unavailable(cfg: AppConfig, sf: SessionFactory) -> None:
    await _add_config(sf, "trading:us", {"kind": "trading", "timeframe": "1h", "symbols": ["US:AAPL"]})
    now = _ts("2026-11-12T15:00:00-05:00")
    svc = StocksService(_cfg(cfg, in_enabled=False, fx_enabled=False), sf, _settings(None),
                        clock=lambda: now, sleep=_no_sleep())
    assert svc.tiingo is None
    try:
        info = await svc.step()
    finally:
        await svc.close()
    assert info["us"]["status"] == "unavailable"
    assert "TIINGO_API_KEY not set" in info["us"]["reason"]
    assert info["in"]["status"] == "disabled" and info["fx"]["status"] == "disabled"
    for model in (Quote, Instrument, Candle, CorporateAction):
        assert await _count(sf, model) == 0
    async with sf() as s:
        hb = await s.get(Heartbeat, "stocks")
    assert hb is not None and hb.info is not None and hb.info["us"]["status"] == "unavailable"


# ---------------------------------------------------------------- NSE

NSE_COLUMNS = [
    "TradDt", "BizDt", "Sgmt", "Src", "FinInstrmTp", "FinInstrmId", "ISIN", "TckrSymb", "SctySrs", "XpryDt",
    "FininstrmActlXpryDt", "StrkPric", "OptnTp", "FinInstrmNm", "OpnPric", "HghPric", "LwPric", "ClsPric",
    "LastPric", "PrvsClsgPric", "UndrlygPric", "SttlmPric", "OpnIntrst", "ChngInOpnIntrst", "TtlTradgVol",
    "TtlTrfVal", "TtlNbOfTxsExctd", "SsnId", "NewBrdLotQty", "Rmks", "Rsvd1", "Rsvd2", "Rsvd3", "Rsvd4",
]


def nse_zip(day: str, stocks: list[tuple[str, str, float, float]], extra_series: bool = True) -> bytes:
    """stocks: (symbol, ISIN, close, prev_close)."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=NSE_COLUMNS)
    w.writeheader()
    for i, (sym, isin, close, prev) in enumerate(stocks):
        w.writerow({c: "" for c in NSE_COLUMNS} | {
            "TradDt": day, "BizDt": day, "Sgmt": "CM", "Src": "NSE", "FinInstrmTp": "STK",
            "FinInstrmId": str(1000 + i), "ISIN": isin, "TckrSymb": sym, "SctySrs": "EQ",
            "FinInstrmNm": f"{sym} LIMITED", "OpnPric": f"{close * 0.99:.2f}", "HghPric": f"{close * 1.01:.2f}",
            "LwPric": f"{close * 0.98:.2f}", "ClsPric": f"{close:.2f}", "LastPric": f"{close:.2f}",
            "PrvsClsgPric": f"{prev:.2f}", "TtlTradgVol": "7500000", "TtlTrfVal": "8668364203.40",
            "TtlNbOfTxsExctd": "100", "SsnId": "F1", "NewBrdLotQty": "1",
        })
    if extra_series:
        w.writerow({c: "" for c in NSE_COLUMNS} | {
            "TradDt": day, "TckrSymb": "GSEC", "SctySrs": "GS", "OpnPric": "100", "HghPric": "101",
            "LwPric": "99", "ClsPric": "100", "PrvsClsgPric": "100", "NewBrdLotQty": "1"})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"BhavCopy_NSE_CM_0_0_0_{day.replace('-', '')}_F_0000.csv", buf.getvalue())
    return out.getvalue()


def test_parse_bhavcopy_filters_eq_and_reads_fields() -> None:
    rows = parse_bhavcopy(nse_zip("2026-11-12", [("INFY", "INE009A01021", 1151.20, 1140.0)]))
    assert len(rows) == 1
    r = rows[0]
    assert (r.symbol, r.isin, r.trade_date, r.close, r.prev_close, r.lot_size) == (
        "INFY", "INE009A01021", "2026-11-12", 1151.20, 1140.0, 1.0)
    assert r.turnover == pytest.approx(8668364203.40) and r.name == "INFY LIMITED"


async def test_nse_process_writes_ist_epochs_and_is_idempotent(cfg: AppConfig, sf: SessionFactory) -> None:
    svc = StocksService(cfg, sf, _settings(), sleep=_no_sleep())
    now = _ts("2026-11-12T20:00:00+05:30")
    day1 = parse_bhavcopy(nse_zip("2026-11-11", [("INFY", "INE009A01021", 1140.0, 1130.0),
                                                 ("SPLITCO", "INE000000001", 400.0, 398.0),
                                                 ("ODDCO", "INE000000002", 100.0, 99.0)]))
    # SPLITCO did a 2:1 split (NSE prev close = 200), ODDCO's prev close moved 5% unexplained
    day2 = parse_bhavcopy(nse_zip("2026-11-12", [("INFY", "INE009A01021", 1151.20, 1140.0),
                                                 ("SPLITCO", "INE000000001", 202.0, 200.0),
                                                 ("ODDCO", "INE000000002", 96.0, 95.0)]))
    try:
        await svc.process_bhavcopy(day1, now)
        res = await svc.process_bhavcopy(day2, now)
        assert res == {"rows": 3, "actions": 2}

        async def snapshot() -> tuple[Any, ...]:
            out = []
            async with sf() as s:
                for m in (Candle, Quote, Instrument, CorporateAction, Incident):
                    rows = (await s.execute(select(m))).scalars().all()
                    out.append(sorted(repr([getattr(r, c.name) for c in m.__table__.columns]) for r in rows))
            return tuple(out)

        before = await snapshot()
        await svc.process_bhavcopy(day2, now + 3600)  # same file again
        assert await snapshot() == before
        await svc.process_bhavcopy(day1, now + 7200)  # an older file never moves quotes/instruments back
        async with sf() as s:
            infy_q = await s.get(Quote, "NSE:INFY")
            assert infy_q is not None and infy_q.session_date == "2026-11-12"
    finally:
        await svc.close()

    open_ts = datetime(2026, 11, 12, 3, 45, tzinfo=UTC).timestamp()  # 09:15 IST
    close_ts = datetime(2026, 11, 12, 10, 0, tzinfo=UTC).timestamp()  # 15:30 IST
    async with sf() as s:
        c = await s.get(Candle, ("NSE:INFY", 1440, open_ts))
        q = await s.get(Quote, "NSE:INFY")
        inst = await s.get(Instrument, "NSE:INFY")
        actions = {a.symbol: a for a in (await s.execute(select(CorporateAction))).scalars()}
        incidents = list((await s.execute(select(Incident).where(Incident.kind == "corporate_action"))).scalars())
        gsec = await s.get(Instrument, "NSE:GSEC")
    assert c is not None and c.close == 1151.20 and c.volume == 7_500_000
    assert q is not None and q.ts == close_ts and q.kind == "official_close" and q.last == 1151.20
    assert q.source == "nse_bhavcopy" and q.bid is None
    assert inst is not None and inst.isin == "INE009A01021" and inst.currency == "INR" and inst.market == "in"
    assert inst.name == "INFY LIMITED" and inst.source_id == "INFY" and inst.lot_size == 1
    assert inst.liquidity == {"daily_value": pytest.approx(8668364203.40), "price": 1151.20, "as_of": "2026-11-12"}
    assert gsec is None  # non-EQ series ignored
    assert "NSE:INFY" not in actions  # 1140 stored == 1140 NSE prev close
    split, odd = actions["NSE:SPLITCO"], actions["NSE:ODDCO"]
    assert (split.kind, split.value, split.ex_date, split.currency) == ("split", 2.0, "2026-11-12", "INR")
    assert odd.kind == "suspect" and odd.value == pytest.approx(100 / 95)
    assert odd.detail is not None and odd.detail["stored_prev_close"] == 100.0
    assert len(incidents) == 2


def test_split_ratio_matching() -> None:
    assert match_split_ratio(2.01) == 2.0
    assert match_split_ratio(1.49) == 1.5
    assert match_split_ratio(9.9) == 10.0
    assert match_split_ratio(0.5) == 0.5  # consolidation 1:2
    assert match_split_ratio(1.05) is None
    assert match_split_ratio(2.2) is None


def nse_handler(files: dict[str, bytes], log: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.host == "nsearchives.nseindia.com"
        assert "Mozilla" in request.headers["user-agent"]
        day = request.url.path.split("_")[-3]  # ..._0_0_0_YYYYMMDD_F_0000.csv.zip
        log.append(day)
        if day in files:
            return httpx.Response(200, content=files[day])
        return httpx.Response(404)

    return handler


def _ymd(d: str) -> str:
    return d.replace("-", "")


async def test_nse_walks_back_on_404_and_stops_at_stored_session(cfg: AppConfig, sf: SessionFactory) -> None:
    stock = [("INFY", "INE009A01021", 1150.0, 1150.0)]
    files = {_ymd(d): nse_zip(d, stock) for d in ("2026-11-10", "2026-11-11", "2026-11-12")}
    log: list[str] = []
    nse = NseClient(transport=httpx.MockTransport(nse_handler(files, log)), sleep=_no_sleep())
    now = _ts("2026-11-13T20:00:00+05:30")  # Friday after the fetch hour; today's file is 404
    svc = StocksService(_cfg(cfg, us_enabled=False, fx_enabled=False), sf, _settings(), nse=nse,
                        clock=lambda: now, sleep=_no_sleep())
    try:
        await svc.process_bhavcopy(parse_bhavcopy(files["20261110"]), now)
        info = await svc.step()
        await svc.step()  # retry is an hour away: no new request
    finally:
        await svc.close()
    assert log == ["20261113", "20261112", "20261111"]  # 10th already stored: walk stops
    assert info["in"]["status"] == "ok" and "not available yet" in info["in"]["reason"]
    assert await _count(sf, Candle, Candle.symbol == "NSE:INFY", Candle.interval_min == 1440) == 3


async def test_nse_first_run_backfills_skipping_weekends_and_holidays(cfg: AppConfig, sf: SessionFactory) -> None:
    files = {
        "20261116": nse_zip("2026-11-16", [("INFY", "INE009A01021", 1160.0, 1151.2)]),
        "20261112": nse_zip("2026-11-12", [("INFY", "INE009A01021", 1151.2, 1140.0)]),
        "20261111": nse_zip("2026-11-11", [("INFY", "INE009A01021", 1140.0, 1130.0)]),
    }  # 13th is a "holiday" (404); 14th/15th are a weekend
    log: list[str] = []
    gaps: list[float] = []

    async def record_sleep(s: float) -> None:
        gaps.append(s)

    nse = NseClient(transport=httpx.MockTransport(nse_handler(files, log)), sleep=_no_sleep())
    now = _ts("2026-11-16T20:00:00+05:30")  # Monday
    svc = StocksService(_cfg(cfg, us_enabled=False, fx_enabled=False), sf, _settings(), nse=nse,
                        clock=lambda: now, sleep=record_sleep, nse_backfill_sessions=3)
    try:
        info = await svc.step()
    finally:
        await svc.close()
    assert log == ["20261116", "20261113", "20261112", "20261111"]
    assert gaps == [1.0, 1.0, 1.0]  # >= 1 s between requests
    assert info["in"]["status"] == "ok"
    assert await _count(sf, CorporateAction) == 0  # processed oldest first: prev closes line up
    async with sf() as s:
        q = await s.get(Quote, "NSE:INFY")
    assert q is not None and q.session_date == "2026-11-16"


# ---------------------------------------------------------------- FX


async def test_fx_upserts_usdinr_once_a_day(cfg: AppConfig, sf: SessionFactory) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path == "/v1/latest"
        assert dict(request.url.params) == {"base": "USD", "symbols": "INR"}
        return httpx.Response(200, text=json.dumps(
            {"amount": 1.0, "base": "USD", "date": "2026-11-12", "rates": {"INR": 94.04}}))

    fx = FxClient(transport=httpx.MockTransport(handler), sleep=_no_sleep())
    now = _ts("2026-11-13T10:00:00+00:00")
    svc = StocksService(_cfg(cfg, us_enabled=False, in_enabled=False), sf, _settings(), fx=fx,
                        clock=lambda: now, sleep=_no_sleep())
    try:
        info = await svc.step()
        await svc.step()
    finally:
        await svc.close()
    assert len(calls) == 1
    assert info["fx"]["status"] == "ok"
    async with sf() as s:
        row = await s.get(FxRate, ("USDINR", "2026-11-12"))
    assert row is not None and row.rate == 94.04 and row.source == "ecb_via_frankfurter" and row.fetched_at == now


async def test_fx_retries_5xx_then_fails_cleanly() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503)

    fx = FxClient(transport=httpx.MockTransport(handler), sleep=_no_sleep(), max_attempts=3)
    try:
        with pytest.raises(FxError, match="failed after 3 attempts"):
            await fx.rate()
    finally:
        await fx.close()
    assert calls["n"] == 3


async def test_nse_missing_session_is_not_mistaken_for_corporate_actions(cfg: AppConfig, sf: SessionFactory) -> None:
    """Regression (live run 2026-11-13): after a skipped session, ~1,585 of 2,750 NSE stocks were flagged
    'suspect', blocking new buys of most Indian stocks. A file-wide mismatch means local history has a gap."""
    svc = StocksService(cfg, sf, _settings(), sleep=_no_sleep())
    now = _ts("2026-11-12T20:00:00+05:30")
    names = [(f"CO{i:03d}", f"INE{i:09d}") for i in range(100)]
    day1 = parse_bhavcopy(nse_zip("2026-11-10", [(n, isin, 100.0, 99.0) for n, isin in names]))
    # 2026-11-11 never arrived; on 2026-11-12 NSE's previous close is the 11th's close (~2% away for most)
    day3 = parse_bhavcopy(nse_zip("2026-11-12", [(n, isin, 103.0, 102.0 if i % 3 else 100.0)
                                                 for i, (n, isin) in enumerate(names)]))
    try:
        await svc.process_bhavcopy(day1, now)
        res = await svc.process_bhavcopy(day3, now)
    finally:
        await svc.close()
    assert res["actions"] == 0
    async with sf() as s:
        assert (await s.execute(select(CorporateAction))).scalars().all() == []
        gaps = (await s.execute(select(Incident).where(Incident.kind == "nse_history_gap"))).scalars().all()
    assert len(gaps) == 1 and "missing from local history" in gaps[0].message


def test_file_budget_survives_restart_and_is_shared(tmp_path) -> None:
    from trading_ai.marketdata.tiingo import FileTiingoBudget, TiingoBudgetExhausted

    clock = [1_794_556_800.0]
    path = str(tmp_path / "tiingo_budget.db")
    a = FileTiingoBudget(path, per_hour=3, per_day=10, clock=lambda: clock[0])
    a.spend()
    a.spend()
    b = FileTiingoBudget(path, per_hour=3, per_day=10, clock=lambda: clock[0])  # a "restarted" process
    b.spend()
    with pytest.raises(TiingoBudgetExhausted):
        b.spend()
    clock[0] += 3601
    a.spend()
    assert b.remaining() == (2, 6)

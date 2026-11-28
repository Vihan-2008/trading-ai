"""Crypto universe refresh and the book-driven (dynamic) Kraken polling set. No network."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from trading_ai.core.config import AppConfig, DiscoveryConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import BookPosition, Candle, Instrument, MarketSnapshot, ModeConfig
from trading_ai.marketdata.crypto_universe import (
    kraken_symbol,
    load_book_symbols,
    refresh_crypto_universe,
)
from trading_ai.marketdata.kraken import KrakenPublicClient
from trading_ai.marketdata.service import EXTRA_OHLC_PER_POLL, MarketDataService

PAIRS: dict[str, dict[str, Any]] = {
    "XXBTZUSD": {"altname": "XBTUSD", "wsname": "XBT/USD", "quote": "ZUSD", "status": "online"},
    "SOLUSD": {"altname": "SOLUSD", "wsname": "SOL/USD", "quote": "ZUSD", "status": "online"},
    "XDGUSD": {"altname": "XDGUSD", "wsname": "XDG/USD", "quote": "ZUSD", "status": "online"},
    "OLDUSD": {"altname": "OLDUSD", "wsname": "OLD/USD", "quote": "ZUSD", "status": "delisted"},
    "XXBTZEUR": {"altname": "XBTEUR", "wsname": "XBT/EUR", "quote": "ZEUR", "status": "online"},
    "ETHTUSD": {"altname": "ETHTUSD", "wsname": "ETH/TUSD", "quote": "TUSD", "status": "online"},
}


def _ticker(last: float, vol: float) -> dict[str, Any]:
    return {"a": [str(last * 1.001), "1", "1"], "b": [str(last * 0.999), "1", "1"],
            "c": [str(last), "0.1"], "v": ["0", str(vol)]}


TICKERS = {"XBTUSD": _ticker(50_000, 1_000), "SOLUSD": _ticker(150, 100_000), "XDGUSD": _ticker(0.2, 1e8),
           "OLDUSD": _ticker(1, 10), "ETHTUSD": _ticker(3000, 10)}


def universe_handler(pairs: dict[str, dict[str, Any]]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/AssetPairs"):
            return httpx.Response(200, text=json.dumps({"error": [], "result": pairs}))
        if request.url.path.endswith("/Ticker"):
            wanted = request.url.params["pair"].split(",")
            return httpx.Response(200, text=json.dumps(
                {"error": [], "result": {p: TICKERS[p] for p in wanted if p in TICKERS}}))
        return httpx.Response(404)

    return handler


async def _instruments(sf: SessionFactory) -> dict[str, Instrument]:
    async with sf() as s:
        return {i.symbol: i for i in (await s.execute(select(Instrument))).scalars()}


def test_kraken_symbol_aliases() -> None:
    assert kraken_symbol("XBT/USD") == "BTC/USD"
    assert kraken_symbol("XDG/USD") == "DOGE/USD"
    assert kraken_symbol("SOL/USD") == "SOL/USD"


async def test_refresh_upserts_usd_pairs_and_deactivates_unlisted(sf: SessionFactory) -> None:
    async with sf() as s:
        s.add(Instrument(symbol="GONE/USD", market="crypto", currency="USD", source_id="GONEUSD",
                         lot_size=0.0, active=True, liquidity=None, updated_at=0.0))
        s.add(Instrument(symbol="NSE:INFY", market="in", currency="INR", source_id="INFY",
                         lot_size=1.0, active=True, liquidity=None, updated_at=0.0))
        await s.commit()
    client = KrakenPublicClient(transport=httpx.MockTransport(universe_handler(PAIRS)))
    try:
        n = await refresh_crypto_universe(client, sf, DiscoveryConfig(), now=1000.0)
    finally:
        await client.close()

    assert n == 4  # BTC, SOL, DOGE, OLD; EUR and TUSD quotes excluded
    inst = await _instruments(sf)
    btc = inst["BTC/USD"]
    assert (btc.market, btc.currency, btc.source_id, btc.lot_size, btc.active) == ("crypto", "USD", "XBTUSD", 0.0, True)
    assert btc.liquidity is not None
    assert btc.liquidity["daily_value"] == pytest.approx(50_000_000)
    assert btc.liquidity["price"] == 50_000 and btc.liquidity["as_of"] == 1000.0
    assert btc.liquidity["spread_pct"] == pytest.approx(0.002, rel=1e-3)
    assert btc.liquidity["kraken_key"] == "XXBTZUSD"
    assert inst["DOGE/USD"].source_id == "XDGUSD"
    assert inst["OLD/USD"].active is False  # listed but not online
    assert inst["GONE/USD"].active is False  # no longer listed: kept, deactivated
    assert inst["NSE:INFY"].active is True  # other markets untouched
    assert "ETH/TUSD" not in inst and "BTC/EUR" not in inst

    # SOL disappears from the listing: row kept, marked inactive, liquidity preserved
    fewer = {k: v for k, v in PAIRS.items() if k != "SOLUSD"}
    client = KrakenPublicClient(transport=httpx.MockTransport(universe_handler(fewer)))
    try:
        await refresh_crypto_universe(client, sf, DiscoveryConfig(), now=2000.0)
    finally:
        await client.close()
    inst = await _instruments(sf)
    assert inst["SOL/USD"].active is False and inst["SOL/USD"].liquidity is not None
    assert inst["BTC/USD"].active is True and inst["BTC/USD"].updated_at == 2000.0


async def test_empty_listing_changes_nothing(sf: SessionFactory) -> None:
    async with sf() as s:
        s.add(Instrument(symbol="BTC/USD", market="crypto", currency="USD", source_id="XBTUSD",
                         lot_size=0.0, active=True, liquidity=None, updated_at=0.0))
        await s.commit()
    client = KrakenPublicClient(transport=httpx.MockTransport(universe_handler(
        {"XXBTZEUR": PAIRS["XXBTZEUR"]})))
    try:
        with pytest.raises(RuntimeError):
            await refresh_crypto_universe(client, sf, DiscoveryConfig(), now=1.0)
    finally:
        await client.close()
    assert (await _instruments(sf))["BTC/USD"].active is True


# ---------------------------------------------------------------- dynamic polling set


async def _seed_books(sf: SessionFactory) -> None:
    async with sf() as s:
        for sym, pair in (("SOL/USD", "SOLUSD"), ("ADA/USD", "ADAUSD"), ("DOT/USD", "DOTUSD"),
                          ("DEAD/USD", "DEADUSD")):
            s.add(Instrument(symbol=sym, market="crypto", currency="USD", source_id=pair, lot_size=0.0,
                             active=sym != "DEAD/USD", liquidity={"kraken_key": pair}, updated_at=0.0))
        s.add(ModeConfig(book_id="trading:crypto", version=1, config_hash="a", created_at=0.0, created_by="t",
                         config={"kind": "trading", "timeframe": "15m", "symbols": ["BTC/USD"]}))
        s.add(ModeConfig(book_id="trading:crypto", version=2, config_hash="b", created_at=0.0, created_by="t",
                         config={"kind": "trading", "timeframe": "1h",
                                 "symbols": ["SOL/USD", "BTC/USD", "DEAD/USD", "US:AAPL"]}))
        s.add(ModeConfig(book_id="investing:crypto", version=1, config_hash="c", created_at=0.0, created_by="t",
                         config={"kind": "investing", "assets": [{"symbol": "ETH/USD", "weight": 0.5},
                                                                 {"symbol": "ADA/USD", "weight": 0.5}]}))
        s.add(BookPosition(book_id="investing:crypto", symbol="DOT/USD", qty=3.0, avg_price=5.0, updated_at=0.0))
        await s.commit()


def kraken_feed_handler(log: list[tuple[str, str, str]]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[1]
        pair = request.url.params.get("pair", "")
        log.append((path, pair, request.url.params.get("interval", "")))
        if path == "Ticker":
            body = {p: {"a": ["10.1", "1", "1"], "b": ["9.9", "1", "1"], "c": ["10", "0.1"], "v": ["0", "5"]}
                    for p in pair.split(",")}
        elif path == "Depth":
            body = {pair: {"bids": [["9.9", "1", "1"]], "asks": [["10.1", "1", "1"]]}}
        elif path == "OHLC":
            iv = int(request.url.params["interval"]) * 60
            rows = [[1_700_000_000 + k * iv, "10", "11", "9", "10.5", "10", "3", 5] for k in range(3)]
            body = {pair: rows, "last": rows[-1][0]}
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=json.dumps({"error": [], "result": body}))

    return handler


async def test_load_book_symbols_uses_latest_config_and_holdings(sf: SessionFactory) -> None:
    await _seed_books(sf)
    bs = await load_book_symbols(sf, "crypto")
    assert bs.trading == {"SOL/USD": "1h", "BTC/USD": "1h", "DEAD/USD": "1h"}  # version 2 wins
    assert bs.investing == {"ETH/USD", "ADA/USD"}
    assert bs.held == {"DOT/USD"}
    assert bs.ordered()[0] == "DOT/USD"
    us = await load_book_symbols(sf, "us")
    assert us.trading == {} and not us.held  # only books ending ":us" count for US


async def test_marketdata_polls_book_symbols_and_extra_intervals(cfg: AppConfig, sf: SessionFactory) -> None:
    await _seed_books(sf)
    log: list[tuple[str, str, str]] = []
    client = KrakenPublicClient(transport=httpx.MockTransport(kraken_feed_handler(log)))
    svc = MarketDataService(cfg, sf, client=client)
    try:
        for _ in range(4):
            await svc.poll_once()
    finally:
        await client.close()

    # configured BTC/ETH + book symbols with an active instrument (DEAD/USD inactive, US:AAPL not crypto)
    assert svc.tracked_symbols == ["BTC/USD", "ETH/USD", "DOT/USD", "SOL/USD", "ADA/USD"]
    async with sf() as s:
        snaps = {m.symbol for m in (await s.execute(select(MarketSnapshot))).scalars()}
        candle_keys = {(c.symbol, c.interval_min) for c in (await s.execute(select(Candle))).scalars()}
    assert {"DOT/USD", "SOL/USD", "ADA/USD"} <= snaps and "DEAD/USD" not in snaps

    # extras: one batched Ticker for their last prices, never a per-symbol Ticker
    ticker_calls = [p for kind, p, _ in log if kind == "Ticker"]
    assert "DOTUSD,SOLUSD,ADAUSD" in ticker_calls
    assert not any(p in ("SOLUSD", "ADAUSD", "DOTUSD") for p in ticker_calls)

    expected = {
        ("BTC/USD", 5), ("ETH/USD", 5), ("DOT/USD", 5), ("SOL/USD", 5), ("ADA/USD", 5),
        ("SOL/USD", 60), ("BTC/USD", 60),  # trading:crypto timeframe 1h
        ("ETH/USD", 1440), ("ADA/USD", 1440),  # investing:crypto daily
    }
    assert candle_keys == expected
    # each extra (symbol, interval) synced once in these back-to-back polls, at most N per poll
    ohlc = [(p, iv) for kind, p, iv in log if kind == "OHLC"]
    extra_ohlc = [x for x in ohlc if x not in (("XBTUSD", "5"), ("ETHUSD", "5"))]
    assert len(extra_ohlc) == len(set(extra_ohlc)) == 7
    assert EXTRA_OHLC_PER_POLL * 4 >= 7


async def test_marketdata_cap_keeps_held_symbols_first(cfg: AppConfig, sf: SessionFactory) -> None:
    await _seed_books(sf)
    small = cfg.model_copy(update={"markets": cfg.markets.model_copy(update={"crypto_max_tracked": 3})})
    log: list[tuple[str, str, str]] = []
    client = KrakenPublicClient(transport=httpx.MockTransport(kraken_feed_handler(log)))
    svc = MarketDataService(small, sf, client=client)
    try:
        await svc.poll_once()
    finally:
        await client.close()
    assert svc.tracked_symbols == ["BTC/USD", "ETH/USD", "DOT/USD"]


async def test_extra_symbol_failure_does_not_break_configured_feed(cfg: AppConfig, sf: SessionFactory) -> None:
    await _seed_books(sf)
    log: list[tuple[str, str, str]] = []
    inner = kraken_feed_handler(log)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("pair") == "SOLUSD" and request.url.path.endswith("/Depth"):
            return httpx.Response(503)
        return inner(request)

    client = KrakenPublicClient(transport=httpx.MockTransport(handler))
    svc = MarketDataService(cfg, sf, client=client)
    try:
        await svc.poll_once()
    finally:
        await client.close()
    async with sf() as s:
        snaps = {m.symbol for m in (await s.execute(select(MarketSnapshot))).scalars()}
    assert {"BTC/USD", "ETH/USD", "DOT/USD", "ADA/USD"} <= snaps and "SOL/USD" not in snaps

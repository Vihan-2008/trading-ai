"""Read-only pair discovery: parsing, filters, ordering. Network is replaced by a mock transport."""

from __future__ import annotations

import json
from typing import Any

import httpx

from trading_ai.core.config import DiscoveryConfig
from trading_ai.marketdata.discovery import evaluate_pair, scan
from trading_ai.marketdata.kraken import KrakenPublicClient, TickerStats, parse_ticker_stats

PAIRS: dict[str, dict[str, Any]] = {
    "XXBTZUSD": {"altname": "XBTUSD", "wsname": "XBT/USD", "quote": "ZUSD", "status": "online"},
    "XETHZUSD": {"altname": "ETHUSD", "wsname": "ETH/USD", "quote": "ZUSD", "status": "online"},
    "DUSTUSD": {"altname": "DUSTUSD", "wsname": "DUST/USD", "quote": "ZUSD", "status": "online"},
    "OLDUSD": {"altname": "OLDUSD", "wsname": "OLD/USD", "quote": "ZUSD", "status": "delisted"},
    "XXBTZEUR": {"altname": "XBTEUR", "wsname": "XBT/EUR", "quote": "ZEUR", "status": "online"},
}


def _ticker(last: float, vol: float, spread: float = 10.0) -> dict[str, Any]:
    return {
        "a": [str(last + spread / 2), "1", "1.000"],
        "b": [str(last - spread / 2), "1", "1.000"],
        "c": [str(last), "0.1"],
        "v": ["0", str(vol)],
    }


TICKERS = {
    "XBTUSD": _ticker(50_000.0, 1_000.0),  # 50M quote volume, tight spread
    "ETHUSD": _ticker(3_000.0, 10_000.0),  # 30M
    "DUSTUSD": _ticker(0.5, 100.0, spread=0.2),  # 50 quote volume: below the floor
    "OLDUSD": _ticker(1.0, 5_000.0),
}


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/AssetPairs"):
        body: dict[str, Any] = {"error": [], "result": PAIRS}
    elif path.endswith("/Ticker"):
        wanted = request.url.params["pair"].split(",")
        body = {"error": [], "result": {p: TICKERS[p] for p in wanted if p in TICKERS}}
    else:
        return httpx.Response(404)
    return httpx.Response(200, text=json.dumps(body))


async def test_scan_orders_eligible_pairs_by_volume_and_flags_the_rest() -> None:
    client = KrakenPublicClient(transport=httpx.MockTransport(_handler))
    try:
        reports = await scan(client, DiscoveryConfig(min_quote_volume_24h=1_000_000))
    finally:
        await client.close()

    by_pair = {r.pair: r for r in reports}
    assert [r.pair for r in reports if r.eligible] == ["XXBTZUSD", "XETHZUSD"]
    assert "XXBTZEUR" not in by_pair  # other quote currencies are out of scope

    assert "status is delisted" in by_pair["OLDUSD"].reasons
    assert not by_pair["OLDUSD"].eligible
    assert any("below" in reason for reason in by_pair["DUSTUSD"].reasons)


def test_evaluate_pair_flags_wide_spread() -> None:
    cfg = DiscoveryConfig(max_spread_pct=0.001)
    meta = {"altname": "XBTUSD", "wsname": "XBT/USD", "quote": "ZUSD", "status": "online"}
    wide = TickerStats(bid=49_900.0, ask=50_100.0, last=50_000.0, volume_24h=1_000.0)
    rep = evaluate_pair("XXBTZUSD", meta, wide, cfg)
    assert not rep.eligible
    assert any(r.startswith("spread") for r in rep.reasons)


def test_evaluate_pair_without_ticker_is_not_eligible() -> None:
    meta = {"altname": "XBTUSD", "wsname": "XBT/USD", "quote": "ZUSD", "status": "online"}
    rep = evaluate_pair("XXBTZUSD", meta, None, DiscoveryConfig())
    assert not rep.eligible
    assert "no ticker data" in rep.reasons


def test_stablecoins_and_fiat_are_excluded() -> None:
    cfg = DiscoveryConfig(min_quote_volume_24h=0)
    good = TickerStats(bid=49_995.0, ask=50_005.0, last=50_000.0, volume_24h=1_000.0)
    usdt = {"altname": "USDTUSD", "wsname": "USDT/USD", "quote": "ZUSD", "status": "online"}
    eur = {"altname": "ZEURZUSD", "wsname": "EUR/USD", "quote": "ZUSD", "status": "online"}
    assert not evaluate_pair("USDTZUSD", usdt, good, cfg).eligible
    assert not evaluate_pair("ZEURZUSD", eur, good, cfg).eligible
    assert "stablecoin or fiat" in evaluate_pair("ZEURZUSD", eur, good, cfg).reasons[0]


def test_parse_ticker_stats_skips_malformed_entries() -> None:
    data = {
        "error": [],
        "result": {
            "XBTUSD": _ticker(50_000.0, 1_000.0),
            "BROKEN": {"a": []},
        },
    }
    stats = parse_ticker_stats(data)
    assert set(stats) == {"XBTUSD"}
    assert stats["XBTUSD"].quote_volume_24h == 1_000.0 * 50_000.0

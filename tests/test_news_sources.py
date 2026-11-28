"""Alternative news sources: strict coin matching, delay labels, quotas, freshness, and proof that API keys never leak
into exceptions, logs or reprs. All offline (MockTransport)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from trading_ai.pipeline import news_sources as ns
from trading_ai.store.guard import open_pipeline_connection
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up

KEY = "AV_TEST_KEY_DO_NOT_USE_1234"
NDKEY = "ND_TEST_KEY_DO_NOT_USE_5678"
NOW = 1_800_000_000.0


def _conn(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "p.db"
    plain = sqlite3.connect(path)
    migrate_up(plain, PIPELINE_MIGRATIONS)
    plain.close()
    return open_pipeline_connection(path)


def _alpha_item(title: str, url: str, when: str, tags: list[str]) -> dict[str, Any]:
    return {"title": title, "url": url, "time_published": when, "source": "x",
            "ticker_sentiment": [{"ticker": t} for t in tags]}


def test_alpha_coin_needs_both_the_source_tag_and_a_strict_title_match() -> None:
    payload = {"feed": [
        _alpha_item("Bitcoin price rallies on ETF inflows", "https://a.example.com/1", "20261109T110000", ["CRYPTO:BTC"]),
        _alpha_item("Ethereum upgrade delayed", "https://a.example.com/2", "20261109T110000", ["CRYPTO:BTC"]),
        _alpha_item("Bitcoin mentioned in passing", "https://a.example.com/3", "20261109T110000", []),
    ]}
    items = ns.parse_alpha(payload, NOW)
    assert [i.coin for i in items] == ["BTC/USD", None, None]


def test_alpha_plan_or_quota_message_is_unavailable_and_its_text_is_not_copied() -> None:
    with pytest.raises(ns.NewsSourceError) as err:
        ns.parse_alpha({"Information": f"Premium endpoint, your key {KEY} needs a plan"}, NOW)
    assert KEY not in str(err.value) and "plan or quota limit" in str(err.value)


def test_alpha_skips_bad_time_and_non_http_urls() -> None:
    payload = {"feed": [
        _alpha_item("Bitcoin rallies", "javascript:alert(1)", "20261109T110000", ["CRYPTO:BTC"]),
        _alpha_item("Bitcoin rallies", "https://a.example.com/4", "bad", ["CRYPTO:BTC"]),
    ]}
    assert ns.parse_alpha(payload, NOW) == []


def test_newsdata_items_are_always_delayed_and_never_fresh_catalysts() -> None:
    payload = {"status": "success", "results": [
        {"title": "Solana network upgrade goes live", "link": "https://b.example.com/1",
         "pubDate": "2026-11-09 11:59:00", "coin": ["solana"]}]}
    (item,) = ns.parse_newsdata(payload, NOW)
    assert item.delayed is True and item.coin == "SOL/USD"
    assert ns.is_fresh(item, NOW) is False


def test_newsdata_error_status_is_unavailable() -> None:
    with pytest.raises(ns.NewsSourceError, match="plan or quota"):
        ns.parse_newsdata({"status": "error", "results": {"message": f"invalid key {NDKEY}"}}, NOW)


def test_twelve_hour_old_alpha_item_is_not_a_fresh_catalyst() -> None:
    old = ns.Article("alphavantage", "https://a.example.com/9", "t", "d", NOW - 12 * 3600, "BTC/USD", False)
    assert ns.is_fresh(old, NOW) is False


def test_store_keeps_delayed_items_out_of_the_catalyst_query(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    fresh = ns.Article("alphavantage", "https://a.example.com/1", "t", "a.example.com", NOW - 600, "BTC/USD", False)
    delayed = ns.Article("newsdata", "https://b.example.com/1", "t", "b.example.com", NOW - 600, "BTC/USD", True)
    assert ns.store(conn, [fresh, delayed], NOW) == 2
    assert [a.source for a in ns.fresh_catalyst_items(conn, "BTC/USD", NOW)] == ["alphavantage"]
    conn.close()


def test_alpha_daily_quota_is_enforced_before_any_request(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json={"feed": []})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(ns.ALPHA_DAILY_CAP):
                await ns.fetch_alpha(client, conn, KEY, NOW, ("CRYPTO:BTC",))
            with pytest.raises(ns.NewsSourceError, match="quota"):
                await ns.fetch_alpha(client, conn, KEY, NOW, ("CRYPTO:BTC",))

    asyncio.run(run())
    assert len(sent) == ns.ALPHA_DAILY_CAP
    assert ns.quota_used(conn, "alphavantage", NOW) == ns.ALPHA_DAILY_CAP
    conn.close()


def test_candidate_reserve_keeps_quota_back_from_broad_queries(tmp_path: Path) -> None:
    conn = _conn(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"feed": []})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(ns.ALPHA_DAILY_CAP - 5):
                await ns.fetch_alpha(client, conn, KEY, NOW, ("CRYPTO:BTC",), reserve=5)
            with pytest.raises(ns.NewsSourceError):
                await ns.fetch_alpha(client, conn, KEY, NOW, ("CRYPTO:BTC",), reserve=5)

    asyncio.run(run())
    conn.close()


def test_a_network_error_never_carries_the_key_into_the_message(tmp_path: Path,
                                                                caplog: pytest.LogCaptureFixture) -> None:
    conn = _conn(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")  # httpx messages can include the full URL

    caplog.set_level(logging.DEBUG)
    errors: list[str] = []

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            try:
                await ns.fetch_alpha(client, conn, KEY, NOW, ("CRYPTO:BTC",))
            except ns.NewsSourceError as exc:
                errors.append(f"{exc} | {exc!r}")

    asyncio.run(run())
    assert errors and KEY not in errors[0] and "ConnectError" in errors[0]
    assert all(KEY not in r.getMessage() for r in caplog.records)
    conn.close()


def test_a_server_error_and_bad_json_never_show_the_key(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    responses = [httpx.Response(500, text=f"echo {KEY}"),
                 httpx.Response(200, content=b"{not json " + KEY.encode())]
    for response in responses:
        async def run(r: httpx.Response = response) -> str:
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req, rr=r: rr)) as client:
                try:
                    await ns.fetch_alpha(client, conn, KEY, NOW, ("CRYPTO:BTC",))
                except ns.NewsSourceError as exc:
                    return f"{exc!r}"
            return ""

        text = asyncio.run(run())
        assert text and KEY not in text
    conn.close()


def test_newsdata_key_never_appears_in_the_error_text(tmp_path: Path) -> None:
    conn = _conn(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout on {request.url}")

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            try:
                await ns.fetch_newsdata(client, conn, NDKEY, NOW)
            except ns.NewsSourceError as exc:
                return f"{exc} {exc!r}"
        return ""

    text = asyncio.run(run())
    assert text and NDKEY not in text and "ReadTimeout" in text
    conn.close()


def test_redact_removes_every_secret() -> None:
    assert ns.redact(f"url?apikey={KEY}&x={NDKEY}", [KEY, NDKEY]) == "url?apikey=***&x=***"

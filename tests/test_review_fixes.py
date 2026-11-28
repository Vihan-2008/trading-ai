"""Regression tests for defects found in the Opus review of 21c55b3..5f12ffd.

1. Log redaction missed `apikey=` URL parameters (Alpha Vantage and NewsData.io put the key in the URL).
2. A delayed-only source (NewsData.io) made news count as available, so an Alpha Vantage outage became a rejection.
3. Alpha Vantage was called every cycle, exhausting the free daily quota early in the UTC day.
4. NEWS triage never saw articles from the new sources.
5. Syndicated copies on two domains counted as two independent outlets ("confirmed").
6. A future timestamp counted as a fresh catalyst.
7. A Groq outage was journaled as a STRATEGIST rejection instead of unavailable.
8. An unexpected error inside a news fetch could abort the whole cycle.
9. set-secrets did not clear the two new key variables.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from trading_ai.core.config import PipelineConfig
from trading_ai.core.logging import JsonFormatter, redact
from trading_ai.marketdata.discovery import DiscoveryConfig
from trading_ai.pipeline import ai_stages, news_sources, runner
from trading_ai.pipeline.service import PipelineService
from trading_ai.store.guard import open_pipeline_connection
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0
AKEY = "AVREVIEWKEY12345"
NKEY = "pub_reviewkey_67890"


# --- 1. log redaction -------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    f"https://www.alphavantage.co/query?function=NEWS_SENTIMENT&apikey={AKEY}&limit=50",
    f"https://newsdata.io/api/1/crypto?apikey={NKEY}&coin=btc",
    f"https://www.alphavantage.co/query?APIKEY={AKEY}",
])
def test_log_redaction_masks_apikey_url_parameters(url: str) -> None:
    out = redact(f"HTTP Request: GET {url} 200 OK")
    assert AKEY not in out and NKEY not in out and "***REDACTED***" in out


def test_a_logged_request_url_never_shows_the_key_even_at_info() -> None:
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1,
                               "HTTP Request: GET %s", (f"https://newsdata.io/api/1/crypto?apikey={NKEY}",), None)
    assert NKEY not in JsonFormatter("pipeline").format(record)


# --- helpers ----------------------------------------------------------------------------------------------


def _live_db(tmp_path: Path) -> Path:
    from sqlalchemy import create_engine

    from trading_ai.core.models import Base

    path = tmp_path / "trading_ai.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return path


def _service(tmp_path: Path, handler: Any, *, alpha: str | None, newsdata: str | None) -> PipelineService:
    return PipelineService(
        cfg=PipelineConfig(enabled=True, alpha_candidate_reserve=5),
        pipeline_db=str(tmp_path / "pipeline.db"),
        live_db_url=f"sqlite+aiosqlite:///{_live_db(tmp_path).as_posix()}",
        kraken_budget_db=str(tmp_path / "budget.db"),
        limits_path=str(ROOT / "config" / "shadow_risk_limits.yaml"),
        discovery_cfg=DiscoveryConfig(),
        taker_fee=0.008,
        client=object(),
        news_http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        alpha_key=alpha,
        newsdata_key=newsdata,
        now=lambda: NOW,
    )


def _pipe(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "p.db"
    plain = sqlite3.connect(path)
    migrate_up(plain, PIPELINE_MIGRATIONS)
    plain.close()
    return open_pipeline_connection(path)


def _newsdata_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "success", "results": []})


# --- 2 and 3. availability and scheduling -----------------------------------------------------------------


async def test_a_delayed_only_source_never_makes_fresh_news_available(tmp_path: Path) -> None:
    svc = _service(tmp_path, _newsdata_ok, alpha=None, newsdata=NKEY)
    conn = open_pipeline_connection(svc.pipeline_db)
    assert await svc._fetch_alt_news(conn, NOW) is False  # NewsData succeeded, but it is delayed
    conn.close()


async def test_fresh_news_needs_a_recent_alpha_success_and_expires(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"feed": []})

    svc = _service(tmp_path, handler, alpha=AKEY, newsdata=None)
    conn = open_pipeline_connection(svc.pipeline_db)
    interval = svc.alpha_interval_s()
    assert interval == pytest.approx(86400 / 20)  # 25 a day minus a reserve of 5
    assert await svc._fetch_alt_news(conn, NOW) is True
    assert await svc._fetch_alt_news(conn, NOW + 60) is True  # not due again: no call, still available
    assert len(calls) == 1
    assert await svc._fetch_alt_news(conn, NOW + 2 * interval + 1) is True  # due again, succeeds
    assert len(calls) == 2
    conn.close()


async def test_alpha_outage_makes_news_unavailable_after_two_intervals(tmp_path: Path) -> None:
    state = {"ok": True}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"feed": []}) if state["ok"] else httpx.Response(503)

    svc = _service(tmp_path, handler, alpha=AKEY, newsdata=None)
    conn = open_pipeline_connection(svc.pipeline_db)
    interval = svc.alpha_interval_s()
    assert await svc._fetch_alt_news(conn, NOW) is True
    state["ok"] = False
    assert await svc._fetch_alt_news(conn, NOW + interval + 1) is True  # one failure inside the window
    assert await svc._fetch_alt_news(conn, NOW + 3 * interval) is False  # no success for two intervals
    conn.close()


async def test_alpha_calls_spread_over_a_day_stay_within_the_broad_allowance(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append("x")
        return httpx.Response(200, json={"feed": []})

    svc = _service(tmp_path, handler, alpha=AKEY, newsdata=None)
    conn = open_pipeline_connection(svc.pipeline_db)
    day_start = NOW - (NOW % 86400)
    for i in range(72):  # one call attempt per 20-minute cycle across one UTC day
        await svc._fetch_alt_news(conn, day_start + i * 1200)
    conn.close()
    assert len(calls) <= news_sources.ALPHA_DAILY_CAP - 5


async def test_an_unexpected_error_in_a_source_is_unavailable_and_does_not_raise(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"weird failure for {request.url}")

    svc = _service(tmp_path, handler, alpha=AKEY, newsdata=None)
    conn = open_pipeline_connection(svc.pipeline_db)
    assert await svc._fetch_alt_news(conn, NOW) is False
    rows = conn.execute("SELECT payload FROM decision_journal WHERE outcome = 'news_source_unavailable'").fetchall()
    conn.close()
    assert rows and "unexpected RuntimeError" in rows[0][0] and AKEY not in rows[0][0]


# --- 4, 5 and 6. triage, dedupe, future timestamps ---------------------------------------------------------


def _article(url: str, title: str, domain: str, seen: float, coin: str = "SOL/USD") -> news_sources.Article:
    return news_sources.Article("alphavantage", url, title, domain, seen, coin, False)


def test_triage_sees_fresh_articles_from_the_new_sources(tmp_path: Path) -> None:
    conn = _pipe(tmp_path)
    news_sources.store(conn, [_article("https://a.example.com/1", "Solana crypto upgrade", "a.example.com", NOW - 60)],
                       NOW)
    assert [a.url for a in news_sources.fresh_items_any_coin(conn, NOW)] == ["https://a.example.com/1"]
    conn.close()


def test_a_demoted_article_cannot_support_a_breakout(tmp_path: Path) -> None:
    conn = _pipe(tmp_path)
    news_sources.store(conn, [_article("https://a.example.com/1", "Solana crypto upgrade", "a.example.com", NOW - 60)],
                       NOW)
    assert runner._alt_catalyst(conn, "SOL/USD", NOW, set())[0] is True
    assert runner._alt_catalyst(conn, "SOL/USD", NOW, {"https://a.example.com/1"}) == \
        (False, "no fresh coin-matched article")
    conn.close()


def test_syndicated_copies_count_once_and_independent_stories_confirm(tmp_path: Path) -> None:
    conn = _pipe(tmp_path)
    news_sources.store(conn, [
        _article("https://a.example.com/1", "Solana crypto upgrade goes live", "a.example.com", NOW - 120),
        _article("https://b.example.org/1", "Solana crypto upgrade goes live!", "b.example.org", NOW - 60),
    ], NOW)
    assert runner._alt_catalyst(conn, "SOL/USD", NOW, set()) == (True, "reported")  # one story, two copies
    news_sources.store(conn, [
        _article("https://c.example.net/2", "Solana token volume surges after upgrade", "c.example.net", NOW - 30)],
        NOW)
    assert runner._alt_catalyst(conn, "SOL/USD", NOW, set()) == (True, "confirmed")
    conn.close()


def test_a_future_timestamp_is_never_a_fresh_catalyst(tmp_path: Path) -> None:
    payload = {"feed": [{"title": "Solana crypto upgrade", "url": "https://a.example.com/1",
                         "time_published": "20270201T000000",  # NOW is 2027-01-15: this is in the future
                         "ticker_sentiment": [{"ticker": "CRYPTO:SOL"}]}]}
    assert news_sources.parse_alpha(payload, NOW) == []  # skipped at parse time
    conn = _pipe(tmp_path)
    news_sources.store(conn, [_article("https://a.example.com/9", "Solana crypto upgrade", "a.example.com",
                                       NOW + 3600)], NOW)
    assert news_sources.fresh_catalyst_items(conn, "SOL/USD", NOW) == []  # and excluded at query time
    conn.close()


# --- 7. model unavailable versus invalid --------------------------------------------------------------------


class _Fake:
    def __init__(self, reply: Any = None, error: Exception | None = None) -> None:
        self.reply, self.error = reply, error

    async def complete_json(self, system: str, user: str) -> Any:
        if self.error is not None:
            raise self.error
        return self.reply


async def test_model_outage_is_unavailable_and_bad_output_is_invalid() -> None:
    assert await ai_stages.choose_setup_detail(_Fake(error=TimeoutError()), ["volume_breakout"]) == (None, "unavailable")
    assert await ai_stages.choose_setup_detail(_Fake(reply={"setup": "x", "reason": "y"}), ["volume_breakout"]) == \
        (None, "invalid")
    assert await ai_stages.choose_setup_detail(_Fake(reply={"setup": "volume_breakout", "reason": "ok"}),
                                               ["volume_breakout"]) == ("volume_breakout", "ok")


# --- 9. set-secrets clears the new key variables ------------------------------------------------------------


def test_set_secrets_clears_the_news_key_variables() -> None:
    text = (ROOT / "deploy" / "set-secrets.ps1").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("Remove-Variable"))
    assert "alpha" in line and "ndkey" in line

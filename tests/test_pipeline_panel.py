"""Dashboard panel data, weekly summary text, and the /api/pipeline route. Temp files only; no network."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import httpx
import pytest

from trading_ai.api.app import create_app
from trading_ai.core.db import SessionFactory
from trading_ai.pipeline import panel
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up

NOW = 1_800_000_000.0
PW = "correct horse battery staple"


def _pipeline(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(path)
    migrate_up(conn, PIPELINE_MIGRATIONS)
    conn.execute("INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (?, 'SOL/USD', 'shadow_would_open', '{}')",
                 (NOW - 3600,))
    conn.execute("INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (?, 'ETH/USD', 'blocked', "
                 "'{\"reason\": \"@everyone <b>x</b>\"}')", (NOW - 3 * 86400,))
    conn.execute("INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (?, 'BTC/USD', 'error', '{}')",
                 (NOW - 30 * 86400,))  # older than the week: not counted
    conn.execute("INSERT INTO news_fetch_log (ts, ok, reason, item_count) VALUES (?, 0, 'HTTP 429', 0)", (NOW - 60,))
    conn.execute("INSERT INTO news_items (url, title, domain, language, seen_utc, coin, retrieved_utc) "
                 "VALUES ('https://a.example.com/1', 'Solana crypto news', 'a.example.com', 'English', ?, 'SOL/USD', ?)",
                 (NOW - 600, NOW - 60))
    conn.commit()
    conn.close()
    return path


def test_missing_database_reports_unavailable_with_attribution(tmp_path: Path) -> None:
    snap = panel.snapshot(tmp_path / "nope.db", now=NOW)
    assert snap["available"] is False and snap["trade_opening"] == "disabled" and snap["mode"] == "shadow"
    assert snap["attribution"] == "Source: GDELT Project (gdeltproject.org)"
    assert snap["attribution_link"] == "https://www.gdeltproject.org/"


def test_snapshot_counts_by_window_and_reports_the_last_news_request(tmp_path: Path) -> None:
    snap = panel.snapshot(_pipeline(tmp_path), now=NOW)
    assert snap["available"] is True
    assert snap["last_24h"] == {"shadow_would_open": 1}
    assert snap["last_7d"] == {"shadow_would_open": 1, "blocked": 1}  # the 30-day-old error is excluded
    assert snap["news_items_6h"] == 1
    assert snap["last_news_fetch"]["ok"] is False and snap["last_news_fetch"]["reason"] == "HTTP 429"


def test_reading_the_panel_never_changes_the_database(tmp_path: Path) -> None:
    path = _pipeline(tmp_path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    panel.snapshot(path, now=NOW)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_unreadable_file_raises_sqlite_error_for_the_route_to_handle(tmp_path: Path) -> None:
    bad = tmp_path / "garbage.db"
    bad.write_bytes(b"this is not a sqlite database at all" * 10)
    with pytest.raises(sqlite3.Error):
        panel.snapshot(bad, now=NOW)


def test_weekly_text_is_counts_only_bounded_and_says_nothing_was_traded(tmp_path: Path) -> None:
    path = _pipeline(tmp_path)
    text = panel.weekly_text(path, now=NOW)
    assert "Would have opened: 1" in text and "Blocked at the gate: 1" in text
    assert "Trade opening disabled; nothing was traded" in text
    assert "Source: GDELT Project (gdeltproject.org)" in text
    assert "@everyone" not in text and "<b>" not in text  # payload text is never copied into the summary
    assert len(text) <= panel.MAX_DISCORD_CHARS
    assert panel.weekly_text(path, now=NOW) == text  # deterministic for the same data


def test_weekly_text_without_a_database_still_states_the_mode(tmp_path: Path) -> None:
    text = panel.weekly_text(tmp_path / "missing.db", now=NOW)
    assert "Trade opening disabled" in text and "Source: GDELT Project (gdeltproject.org)" in text


async def test_route_is_not_configured_by_default(sf: SessionFactory) -> None:
    transport = httpx.ASGITransport(app=create_app(sf))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        body = (await c.get("/api/pipeline")).json()
    assert body == {"configured": False, "mode": "shadow", "trade_opening": "disabled"}


async def test_route_reports_counts_when_configured(sf: SessionFactory, tmp_path: Path) -> None:
    path = _pipeline(tmp_path)
    transport = httpx.ASGITransport(app=create_app(sf, pipeline_db_path=str(path)))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        body = (await c.get("/api/pipeline")).json()
    assert body["configured"] is True and body["available"] is True
    assert body["attribution"] == "Source: GDELT Project (gdeltproject.org)"


async def test_route_says_unreadable_instead_of_crashing(sf: SessionFactory, tmp_path: Path) -> None:
    bad = tmp_path / "garbage.db"
    bad.write_bytes(b"not a database" * 50)
    transport = httpx.ASGITransport(app=create_app(sf, pipeline_db_path=str(bad)))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        body = (await c.get("/api/pipeline")).json()
    assert body == {"configured": True, "available": False, "error": "pipeline database unreadable"}


async def test_route_needs_login_when_a_password_is_set(sf: SessionFactory, tmp_path: Path) -> None:
    transport = httpx.ASGITransport(app=create_app(sf, PW, pipeline_db_path=str(_pipeline(tmp_path))))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        assert (await c.get("/api/pipeline")).status_code == 401
        ok = await c.get("/api/pipeline", auth=("admin", PW))
        assert ok.status_code == 200 and ok.json()["configured"] is True


async def test_dashboard_shows_the_gdelt_credit_and_link(sf: SessionFactory) -> None:
    transport = httpx.ASGITransport(app=create_app(sf))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        page = (await c.get("/")).text
    assert "Source: GDELT Project (gdeltproject.org)" in page
    assert 'href="https://www.gdeltproject.org/"' in page
    assert "trade opening disabled" in page

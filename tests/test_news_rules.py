"""News rules agreed after the free-source tests (no fresh free news source exists today):

  * pullback and mean-reversion setups without a fresh, source-verified catalyst: review INCOMPLETE, recorded as a
    separate hypothetical, never approved, never a would-open;
  * the same setups WITH a fresh catalyst proceed to the normal gates;
  * delayed news (NewsData.io) is background only and never counts as fresh;
  * every cycle records whether fresh news was available, and the dashboard and weekly summary show it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from trading_ai.pipeline import news_sources, panel, runner
from trading_ai.pipeline import risk_manager as rm
from trading_ai.pipeline.scout_chart import Setup
from trading_ai.pipeline.universe import Member
from trading_ai.store.guard import open_pipeline_connection
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up
from trading_ai.strategies.base import Candles

NOW = 1_800_000_000.0


def _live(tmp_path: Path) -> Path:
    from sqlalchemy import create_engine

    from trading_ai.core.models import Base

    path = tmp_path / "trading_ai.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO account (id, cash, starting_cash, peak_equity, day, day_start_equity, updated_at) "
                 "VALUES (1, 10000, 10000, 10000, '2027-01-15', 10000, 0)")
    conn.commit()
    conn.close()
    return path


def _pipe(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "pipeline.db"
    plain = sqlite3.connect(path)
    migrate_up(plain, PIPELINE_MIGRATIONS)
    plain.close()
    return open_pipeline_connection(path)


class _Src:
    def candles(self, symbol: str) -> Candles:
        close = np.linspace(100, 110, 120)
        vol = np.full(120, 10.0)
        return Candles(np.arange(120, dtype=float) * 300, close, close + 0.5, close - 0.5, close, vol)

    def book(self, symbol: str) -> tuple[list[list[float]], list[list[float]]]:
        return [[109.99, 1e6]], [[110.01, 1e6]]


class _Approve:
    async def complete(self, system: str, user: str) -> str:
        return '{"verdict": "approve", "reason": "fine"}'


async def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup_name: str, *, alt_news_ok: bool) -> Any:
    # A fixed setup with a wide ATR so the plan clears costs; the chart itself is tested elsewhere.
    monkeypatch.setattr(runner, "scout", lambda sym, c: [])
    monkeypatch.setattr(runner, "chart", lambda sym, c: Setup(sym, setup_name, 110.0, 6.0, "fixture"))
    member = Member(pair="SOL/USD", altname="SOLUSD", status="online", tier="A", eligible=True, reasons=(),
                    shadow_only=False)
    pipe = _pipe(tmp_path)
    summary = await runner.cycle(
        pipe, mode="shadow", live_db_path=str(_live(tmp_path)), members=[member], candles=_Src(), books=_Src(),
        news_http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
        prices={}, caps=rm.Caps(), taker_fee=0.008, reviewer=_Approve(), alt_news_ok=alt_news_ok, now=lambda: NOW)
    return pipe, summary


@pytest.mark.parametrize("setup_name", ["trend_pullback", "range_mean_reversion"])
async def test_no_fresh_catalyst_makes_the_review_incomplete_and_hypothetical(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup_name: str) -> None:
    pipe, summary = await _run(tmp_path, monkeypatch, setup_name, alt_news_ok=False)
    assert summary.outcomes == {"hypothetical": 1}
    assert "shadow_would_open" not in summary.outcomes
    assert pipe.execute("SELECT COUNT(*) FROM verdicts WHERE gate = 'skeptic'").fetchone()[0] == 0  # never reviewed
    row = pipe.execute("SELECT payload FROM decision_journal WHERE outcome = 'hypothetical'").fetchone()[0]
    assert "review incomplete" in row and '"entry"' in row and '"stop"' in row  # tracked for later outcome checks
    pipe.close()


async def test_a_delayed_article_never_counts_as_a_fresh_catalyst(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = _pipe(tmp_path)
    news_sources.store(pipe, [news_sources.Article("newsdata", "https://b.example.com/1", "Solana crypto upgrade",
                                                   "b.example.com", NOW - 60, "SOL/USD", True)], NOW)
    pipe.close()
    pipe, summary = await _run(tmp_path, monkeypatch, "trend_pullback", alt_news_ok=True)
    assert summary.outcomes == {"hypothetical": 1}  # source succeeded, but the only article is delayed
    pipe.close()


async def test_a_fresh_verified_catalyst_lets_the_setup_reach_the_normal_gates(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = _pipe(tmp_path)
    news_sources.store(pipe, [news_sources.Article("alphavantage", "https://a.example.com/1",
                                                   "Solana crypto network upgrade goes live", "a.example.com",
                                                   NOW - 600, "SOL/USD", False)], NOW)
    pipe.close()
    pipe, summary = await _run(tmp_path, monkeypatch, "trend_pullback", alt_news_ok=True)
    assert "hypothetical" not in summary.outcomes
    assert pipe.execute("SELECT COUNT(*) FROM verdicts WHERE gate = 'skeptic'").fetchone()[0] == 1
    pipe.close()


async def test_fresh_news_state_reaches_the_panel_and_the_weekly_summary(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipe, _ = await _run(tmp_path, monkeypatch, "trend_pullback", alt_news_ok=False)
    pipe.close()
    snap = panel.snapshot(tmp_path / "pipeline.db", now=NOW)
    assert snap["fresh_news_available"] is False
    assert snap["fresh_news_unavailable_cycles_24h"] == 1 and snap["cycles_24h"] == 1
    text = panel.weekly_text(tmp_path / "pipeline.db", now=NOW)
    assert "Fresh news: UNAVAILABLE" in text and "Hypothetical" in text

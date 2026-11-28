"""Learning job: inactive by default, waits for both start conditions, reports only, and never writes or approves."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from trading_ai.pipeline import learning_job
from trading_ai.store.guard import open_pipeline_connection
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up

DAY = 86400.0
NOW = 1_800_000_000.0


def _db(tmp_path: Path, *, first_ts: float, scored: int, other: int = 0) -> Path:
    path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(path)
    migrate_up(conn, PIPELINE_MIGRATIONS)
    rows = [(first_ts, "SOL/USD", "shadow_would_open", "{}")] + [(first_ts + i, "ETH/USD", "blocked", "{}") for i in range(scored - 1)]
    rows += [(first_ts + i, "BTC/USD", "rejected", "{}") for i in range(other)]
    conn.executemany("INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return path


def test_disabled_by_default_and_does_not_even_read_the_database(tmp_path: Path) -> None:
    path = _db(tmp_path, first_ts=NOW - 60 * DAY, scored=300)
    conn = open_pipeline_connection(path)
    result = learning_job.run(conn, enabled=False, now=NOW)
    assert result.status == "inactive" and result.report is None
    conn.close()


def test_waits_for_thirty_days_even_with_enough_decisions(tmp_path: Path) -> None:
    path = _db(tmp_path, first_ts=NOW - 29 * DAY, scored=250)
    conn = open_pipeline_connection(path)
    result = learning_job.run(conn, enabled=True, now=NOW)
    assert result.status == "not_yet" and "29.0 of 30 shadow days" in result.reason
    conn.close()


def test_waits_for_two_hundred_scored_decisions_even_after_thirty_days(tmp_path: Path) -> None:
    path = _db(tmp_path, first_ts=NOW - 40 * DAY, scored=199, other=500)  # rejected rows do not count as scored
    conn = open_pipeline_connection(path)
    result = learning_job.run(conn, enabled=True, now=NOW)
    assert result.status == "not_yet" and "199 of 200 scored decisions" in result.reason
    conn.close()


def _contents(conn: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in sorted(tables)}


def test_runs_a_report_only_when_both_conditions_hold_and_changes_nothing(tmp_path: Path) -> None:
    path = _db(tmp_path, first_ts=NOW - 31 * DAY, scored=200, other=10)
    conn = open_pipeline_connection(path)
    before = _contents(conn)
    result = learning_job.run(conn, enabled=True, now=NOW)
    assert result.status == "ran"
    assert result.report is not None and result.report["changes_applied"] == 0
    assert result.report["scored_decisions"] == 200
    assert _contents(conn) == before  # no table gained, lost or changed a row
    conn.close()


def test_the_module_has_no_path_to_strategy_or_limit_changes() -> None:
    source = Path(learning_job.__file__).read_text(encoding="utf-8")
    for forbidden in ("registry", "pending_approval", "risk_limits", "ledger", "INSERT", "UPDATE", "DELETE"):
        assert forbidden not in source, forbidden

"""Stage 3 storage: migrations and rollback, the ledger write boundary, atomic fills, the journal, and the shared
GDELT limiter. Local SQLite files in a temporary folder only."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from trading_ai.store import gdelt_limiter
from trading_ai.store.guard import (
    open_agent_connection,
    open_pipeline_connection,
    open_risk_connection,
    record_fill,
)
from trading_ai.store.migrations import (
    LEDGER_MIGRATIONS,
    LEDGER_V1,
    PIPELINE_MIGRATIONS,
    Migration,
    current_version,
    migrate_down,
    migrate_up,
)


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    path = tmp_path / "ledger.db"
    conn = sqlite3.connect(path)
    migrate_up(conn, LEDGER_MIGRATIONS)
    conn.execute("INSERT INTO account (id, cash, starting_cash, peak_equity, day, day_start_equity, updated_at) "
                 "VALUES (1, 10000, 10000, 10000, '2026-11-09', 10000, 0)")
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def pipeline(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(path)
    migrate_up(conn, PIPELINE_MIGRATIONS)
    conn.close()
    return path


# --- migrations -------------------------------------------------------------------------------------


def test_migrations_apply_and_roll_back_cleanly(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "m.db")
    assert migrate_up(conn, PIPELINE_MIGRATIONS) == [101, 102, 103, 104, 105, 106]
    assert current_version(conn) == 106
    assert migrate_down(conn, PIPELINE_MIGRATIONS, to_version=0) == [106, 105, 104, 103, 102, 101]
    assert current_version(conn) == 0
    # and forward again after the rollback
    assert migrate_up(conn, PIPELINE_MIGRATIONS) == [101, 102, 103, 104, 105, 106]


def test_a_failing_migration_leaves_the_version_unchanged(tmp_path: Path) -> None:
    broken = Migration(version=900, name="broken", up=("CREATE TABLE ok_t (x INT)", "THIS IS NOT SQL"), down=())
    conn = sqlite3.connect(tmp_path / "b.db")
    with pytest.raises(sqlite3.OperationalError):
        migrate_up(conn, (broken,))
    assert current_version(conn) == 0
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "ok_t" not in tables  # the first statement was rolled back with the failed one


def test_rollback_refuses_a_migration_without_a_down_script(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "d.db")
    migrate_up(conn, (LEDGER_V1,))
    with pytest.raises(RuntimeError):
        migrate_down(conn, (), to_version=0)


def test_journal_is_append_only(pipeline: Path) -> None:
    conn = open_pipeline_connection(pipeline)
    conn.execute("INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (1, 'BTC/USD', 'rejected', '{}')")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE decision_journal SET outcome = 'opened'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM decision_journal")
    conn.close()


# --- ledger write boundary --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO positions (symbol, qty, avg_price, realized_pnl, updated_at) VALUES ('X', 1, 1, 0, 0)",
        "UPDATE account SET cash = 0",
        "DELETE FROM fills",
        "INSERT INTO fills (ts, intent_id, symbol, side, qty, price, notional, fee, realized_pnl) "
        "VALUES (1, 1, 'X', 'buy', 1, 1, 1, 0, 0)",
        "CREATE TABLE sneaky (x INT)",
        "DROP TABLE fills",
        "ALTER TABLE positions ADD COLUMN extra TEXT",
        "ATTACH DATABASE ':memory:' AS other",
        "PRAGMA journal_mode=DELETE",
    ],
)
def test_agent_connection_cannot_write_ledger_or_change_schema(ledger: Path, sql: str) -> None:
    conn = open_agent_connection(ledger)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(sql)
    conn.close()


def test_agent_connection_can_still_read_the_ledger(ledger: Path) -> None:
    conn = open_agent_connection(ledger)
    assert conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()[0] == 10000
    conn.close()


def test_agent_connection_is_read_only_at_file_level(ledger: Path) -> None:
    conn = open_agent_connection(ledger)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("INSERT INTO decision_journal (ts) VALUES (1)")  # no such table, and read-only
    conn.close()


def test_risk_connection_writes_a_fill_atomically(ledger: Path) -> None:
    conn = open_risk_connection(ledger)
    fill_id = record_fill(
        conn, ts=10.0, intent_id=1, symbol="BTC/USD", side="buy", qty=0.1, price=50_000, notional=5_000,
        fee=13.0, realized_pnl=0.0, new_cash=4_987.0, new_position_qty=0.1, new_avg_price=50_130.0,
        new_position_realized=0.0,
    )
    assert fill_id == 1
    assert conn.execute("SELECT cash FROM account").fetchone()[0] == pytest.approx(4_987.0)
    assert conn.execute("SELECT qty FROM positions WHERE symbol='BTC/USD'").fetchone()[0] == pytest.approx(0.1)
    conn.close()


def test_a_failed_fill_leaves_no_partial_change(ledger: Path) -> None:
    conn = open_risk_connection(ledger)
    with pytest.raises(sqlite3.IntegrityError):
        record_fill(
            conn, ts=10.0, intent_id=1, symbol="BTC/USD", side="buy", qty=-1, price=50_000, notional=5_000,
            fee=13.0, realized_pnl=0.0, new_cash=0.0, new_position_qty=0.1, new_avg_price=50_000.0,
            new_position_realized=0.0,
        )
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0
    assert conn.execute("SELECT cash FROM account").fetchone()[0] == pytest.approx(10_000.0)
    conn.close()


def test_pipeline_connection_cannot_write_ledger_tables_even_in_the_ledger_file(ledger: Path) -> None:
    conn = open_pipeline_connection(ledger)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE account SET cash = 0")
    conn.close()


# --- shared GDELT limiter -----------------------------------------------------------------------------


def test_limiter_is_shared_across_connections(pipeline: Path) -> None:
    clock = [1_000_000.0]
    a = sqlite3.connect(pipeline, isolation_level=None)
    b = sqlite3.connect(pipeline, isolation_level=None)
    assert gdelt_limiter.acquire(a, now=lambda: clock[0]).allowed is True
    grant = gdelt_limiter.acquire(b, now=lambda: clock[0] + 1)  # another tool, one second later
    assert grant.allowed is False and grant.wait_s == pytest.approx(5.0)
    clock[0] += 6
    assert gdelt_limiter.acquire(b, now=lambda: clock[0]).allowed is True
    a.close()
    b.close()


def test_a_429_pauses_every_connection_for_thirty_minutes(pipeline: Path) -> None:
    clock = [2_000_000.0]
    a = sqlite3.connect(pipeline, isolation_level=None)
    b = sqlite3.connect(pipeline, isolation_level=None)
    gdelt_limiter.record_status(a, 429, now=lambda: clock[0])
    clock[0] += 60
    grant = gdelt_limiter.acquire(b, now=lambda: clock[0])
    assert grant.allowed is False and "paused" in grant.reason
    clock[0] += gdelt_limiter.BACKOFF_429_S
    assert gdelt_limiter.acquire(b, now=lambda: clock[0]).allowed is True
    a.close()
    b.close()


def test_daily_cap_is_enforced(pipeline: Path) -> None:
    clock = [3_000_000.0]
    conn = sqlite3.connect(pipeline, isolation_level=None)
    conn.execute("UPDATE gdelt_limiter SET day = ?, day_count = ? WHERE id = 1",
                 (gdelt_limiter._utc_day(clock[0]), gdelt_limiter.DAILY_CAP))
    grant = gdelt_limiter.acquire(conn, now=lambda: clock[0])
    assert grant.allowed is False and "daily cap" in grant.reason
    conn.close()

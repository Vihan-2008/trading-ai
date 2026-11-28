"""Versioned, reversible SQLite migrations.

Each migration has an up and a down script. Every step runs in its own transaction. A failed step rolls back and
leaves the recorded version unchanged. No third-party migration library is used: the schema is small and this keeps
the dependency set unchanged (see STAGE3_DESIGN.md, R4.1).
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    up: tuple[str, ...]
    down: tuple[str, ...]


# --- ledger file: the only writes to these tables come from the risk process -------------------------
LEDGER_V1 = Migration(
    version=1,
    name="ledger_core",
    up=(
        """CREATE TABLE account (
             id INTEGER PRIMARY KEY CHECK (id = 1),
             cash REAL NOT NULL,
             starting_cash REAL NOT NULL,
             peak_equity REAL NOT NULL,
             day TEXT NOT NULL,
             day_start_equity REAL NOT NULL,
             updated_at REAL NOT NULL)""",
        """CREATE TABLE positions (
             symbol TEXT PRIMARY KEY,
             qty REAL NOT NULL DEFAULT 0,
             avg_price REAL NOT NULL DEFAULT 0,
             realized_pnl REAL NOT NULL DEFAULT 0,
             updated_at REAL NOT NULL)""",
        """CREATE TABLE fills (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             intent_id INTEGER NOT NULL,
             symbol TEXT NOT NULL,
             side TEXT NOT NULL CHECK (side IN ('buy','sell')),
             qty REAL NOT NULL CHECK (qty > 0),
             price REAL NOT NULL CHECK (price > 0),
             notional REAL NOT NULL,
             fee REAL NOT NULL,
             realized_pnl REAL NOT NULL)""",
    ),
    down=("DROP TABLE fills", "DROP TABLE positions", "DROP TABLE account"),
)

# --- pipeline file: written by pipeline processes; never touches ledger tables ------------------------
PIPELINE_V1 = Migration(
    version=101,
    name="pipeline_journal",
    up=(
        """CREATE TABLE decision_journal (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             symbol TEXT NOT NULL,
             outcome TEXT NOT NULL,
             payload TEXT NOT NULL)""",
        # append-only: the journal cannot be edited or deleted, even by the pipeline itself
        """CREATE TRIGGER decision_journal_no_update BEFORE UPDATE ON decision_journal
             BEGIN SELECT RAISE(ABORT, 'decision_journal is append-only'); END""",
        """CREATE TRIGGER decision_journal_no_delete BEFORE DELETE ON decision_journal
             BEGIN SELECT RAISE(ABORT, 'decision_journal is append-only'); END""",
    ),
    down=(
        "DROP TRIGGER decision_journal_no_delete",
        "DROP TRIGGER decision_journal_no_update",
        "DROP TABLE decision_journal",
    ),
)

PIPELINE_V2 = Migration(
    version=102,
    name="pipeline_budget_and_gdelt",
    up=(
        """CREATE TABLE model_budget (
             day TEXT NOT NULL,
             provider TEXT NOT NULL,
             tokens INTEGER NOT NULL DEFAULT 0,
             requests INTEGER NOT NULL DEFAULT 0,
             PRIMARY KEY (day, provider))""",
        """CREATE TABLE gdelt_limiter (
             id INTEGER PRIMARY KEY CHECK (id = 1),
             last_request_ts REAL NOT NULL DEFAULT 0,
             paused_until REAL NOT NULL DEFAULT 0,
             day TEXT NOT NULL DEFAULT '',
             day_count INTEGER NOT NULL DEFAULT 0)""",
        "INSERT INTO gdelt_limiter (id) VALUES (1)",
        """CREATE TABLE news_items (
             url TEXT PRIMARY KEY,
             title TEXT NOT NULL,
             domain TEXT NOT NULL,
             language TEXT NOT NULL,
             seen_utc REAL NOT NULL,
             coin TEXT,
             retrieved_utc REAL NOT NULL)""",
    ),
    down=("DROP TABLE news_items", "DROP TABLE gdelt_limiter", "DROP TABLE model_budget"),
)

PIPELINE_V3 = Migration(
    version=103,
    name="news_fetch_log",
    up=(
        """CREATE TABLE news_fetch_log (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
             reason TEXT NOT NULL,
             item_count INTEGER NOT NULL DEFAULT 0)""",
    ),
    down=("DROP TABLE news_fetch_log",),
)

PIPELINE_V4 = Migration(
    version=104,
    name="candidates_plans_verdicts_holdout",
    up=(
        """CREATE TABLE candidates (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             symbol TEXT NOT NULL,
             setup TEXT,
             tier TEXT NOT NULL,
             reference_price REAL,
             atr REAL,
             news_level TEXT,
             status TEXT NOT NULL,
             reason TEXT NOT NULL)""",
        """CREATE TABLE plans (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             candidate_id INTEGER NOT NULL REFERENCES candidates(id),
             symbol TEXT NOT NULL,
             setup TEXT NOT NULL,
             entry REAL NOT NULL,
             stop REAL NOT NULL,
             target REAL NOT NULL,
             horizon_hours REAL NOT NULL,
             cost_per_unit REAL NOT NULL,
             validated INTEGER NOT NULL CHECK (validated IN (0, 1)),
             reason TEXT NOT NULL)""",
        """CREATE TABLE verdicts (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             plan_id INTEGER NOT NULL REFERENCES plans(id),
             gate TEXT NOT NULL CHECK (gate IN ('risk', 'skeptic')),
             approved INTEGER NOT NULL CHECK (approved IN (0, 1)),
             notional REAL NOT NULL DEFAULT 0,
             binding TEXT NOT NULL,
             reason TEXT NOT NULL)""",
        """CREATE TABLE holdout_log (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             ts REAL NOT NULL,
             symbol TEXT NOT NULL,
             setup TEXT NOT NULL,
             note TEXT NOT NULL)""",
    ),
    down=("DROP TABLE holdout_log", "DROP TABLE verdicts", "DROP TABLE plans", "DROP TABLE candidates"),
)

PIPELINE_V5 = Migration(
    version=105,
    name="pipeline_state_and_heartbeat",
    up=(
        """CREATE TABLE pipeline_state (
             key TEXT PRIMARY KEY,
             value TEXT NOT NULL,
             updated REAL NOT NULL)""",
        """CREATE TABLE pipeline_heartbeat (
             id INTEGER PRIMARY KEY CHECK (id = 1),
             ts REAL NOT NULL,
             pid INTEGER NOT NULL,
             status TEXT NOT NULL,
             info TEXT)""",
        "INSERT INTO pipeline_heartbeat (id, ts, pid, status, info) VALUES (1, 0, 0, 'never', NULL)",
    ),
    down=("DROP TABLE pipeline_heartbeat", "DROP TABLE pipeline_state"),
)

PIPELINE_V6 = Migration(
    version=106,
    name="articles_and_quota",
    up=(
        """CREATE TABLE articles (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             source TEXT NOT NULL,
             url TEXT NOT NULL,
             title TEXT NOT NULL,
             domain TEXT NOT NULL,
             seen_utc REAL NOT NULL,
             coin TEXT,
             delayed INTEGER NOT NULL CHECK (delayed IN (0, 1)),
             retrieved_utc REAL NOT NULL,
             UNIQUE (source, url))""",
        """CREATE TABLE news_quota (
             day TEXT NOT NULL,
             source TEXT NOT NULL,
             used INTEGER NOT NULL DEFAULT 0,
             PRIMARY KEY (day, source))""",
    ),
    down=("DROP TABLE news_quota", "DROP TABLE articles"),
)

LEDGER_MIGRATIONS = (LEDGER_V1,)
PIPELINE_MIGRATIONS = (PIPELINE_V1, PIPELINE_V2, PIPELINE_V3, PIPELINE_V4, PIPELINE_V5, PIPELINE_V6)


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)"
    )


def current_version(conn: sqlite3.Connection) -> int:
    _ensure_table(conn)
    row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def migrate_up(conn: sqlite3.Connection, migrations: tuple[Migration, ...]) -> list[int]:
    """Apply every pending migration in order. Each runs in its own transaction."""
    applied: list[int] = []
    _ensure_table(conn)
    done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    for m in sorted(migrations, key=lambda x: x.version):
        if m.version in done:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in m.up:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (m.version, m.name, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        applied.append(m.version)
    return applied


def migrate_down(conn: sqlite3.Connection, migrations: tuple[Migration, ...], to_version: int) -> list[int]:
    """Roll back, newest first, every applied migration above to_version."""
    reverted: list[int] = []
    _ensure_table(conn)
    by_version = {m.version: m for m in migrations}
    applied = sorted((r[0] for r in conn.execute("SELECT version FROM schema_migrations")), reverse=True)
    for version in applied:
        if version <= to_version:
            break
        m = by_version.get(version)
        if m is None:
            raise RuntimeError(f"no down script for version {version}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in m.down:
                conn.execute(stmt)
            conn.execute("DELETE FROM schema_migrations WHERE version = ?", (version,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        reverted.append(version)
    return reverted

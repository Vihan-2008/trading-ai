"""Read-only access to the LIVE SQLite database (trading_ai.db), with a reconciliation check.

Rules:
  * the file is opened with mode=ro through the agent connection (writes refused by the authorizer);
  * nothing calls init_db or create_all on it, so it is never migrated;
  * the SCHEMA must not change. Any schema change stops the pipeline.
  * NORMAL live activity is allowed: cash, positions, heartbeats, pending intents, and new fills.
  * every NEW fill must reconcile: it needs an approved or resized risk decision with the same intent_id, and the
    intent must exist in order_intents. A fill that does not reconcile is evidence of a write from outside the live
    risk service, and the pipeline stops.

The live risk service writes its RiskDecisionRow and FillRow in one transaction with the same intent id
(risk/service.py), so a legitimate fill always has a matching decision row.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from trading_ai.store.guard import open_agent_connection

RECONCILED = ("fills", "risk_decisions", "order_intents")  # tables whose new rows are reconciled
APPROVED_OUTCOMES = ("approved", "resized")
SQLITE_PREFIX = "sqlite+aiosqlite:///"


class LiveDatabaseChanged(RuntimeError):
    """The live database changed in a way the shadow pipeline must not accept. The pipeline stops."""


@dataclass(frozen=True)
class LiveSnapshot:
    schema_sha256: str
    max_ids: dict[str, int] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps({"schema": self.schema_sha256, "max_ids": self.max_ids}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> LiveSnapshot:
        data = json.loads(text)
        return cls(schema_sha256=str(data["schema"]), max_ids={k: int(v) for k, v in data["max_ids"].items()})


@dataclass(frozen=True)
class Reconciliation:
    new_fills: int
    new_decisions: int
    limits_hashes: tuple[str, ...]  # limits_hash values on new decisions (informational)


def live_sqlite_path(database_url: str) -> Path:
    """Only a local SQLite file can be read by the shadow pipeline. Anything else is refused."""
    if not database_url.startswith(SQLITE_PREFIX):
        raise ValueError("shadow pipeline reads only a local SQLite live database")
    raw = database_url[len(SQLITE_PREFIX):]
    if not raw:
        raise ValueError("live database path is empty")
    return Path(raw)


def _schema_hash(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index', 'trigger') "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return hashlib.sha256(repr(rows).encode()).hexdigest()


def snapshot(path: str | Path) -> LiveSnapshot:
    """Schema hash and the highest row id of each reconciled table. Read-only."""
    conn = open_agent_connection(path)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        max_ids: dict[str, int] = {}
        for table in RECONCILED:
            if table in names:
                max_ids[table] = int(conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0])  # noqa: S608
        return LiveSnapshot(schema_sha256=_schema_hash(conn), max_ids=max_ids)
    finally:
        conn.close()


def reconcile(path: str | Path, baseline: LiveSnapshot) -> Reconciliation:
    """Check every row added since `baseline`. Raises LiveDatabaseChanged on a schema change or an unmatched fill."""
    conn = open_agent_connection(path)
    try:
        if _schema_hash(conn) != baseline.schema_sha256:
            raise LiveDatabaseChanged("live schema changed (tables, indexes or triggers)")
        fills = conn.execute(
            "SELECT id, intent_id FROM fills WHERE id > ? ORDER BY id", (baseline.max_ids.get("fills", 0),)
        ).fetchall()
        decisions = conn.execute(
            "SELECT id, limits_hash FROM risk_decisions WHERE id > ? ORDER BY id",
            (baseline.max_ids.get("risk_decisions", 0),),
        ).fetchall()
        unmatched: list[str] = []
        for fill_id, intent_id in fills:
            row = conn.execute(
                "SELECT 1 FROM risk_decisions d JOIN order_intents o ON o.id = d.intent_id "
                "WHERE d.intent_id = ? AND d.outcome IN (?, ?)",
                (intent_id, *APPROVED_OUTCOMES),
            ).fetchone()
            if row is None:
                unmatched.append(f"fill {fill_id} (intent {intent_id})")
        if unmatched:
            raise LiveDatabaseChanged(f"unreconciled live fills, not from the live risk service: {unmatched[:5]}")
        return Reconciliation(
            new_fills=len(fills),
            new_decisions=len(decisions),
            limits_hashes=tuple(sorted({str(r[1]) for r in decisions})),
        )
    finally:
        conn.close()

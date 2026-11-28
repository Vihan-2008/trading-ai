"""Write boundary for the ledger file.

Agent connections get a SQLite authorizer that refuses any write to ledger tables, any schema change, and any ATTACH.
Only the risk process opens a writable ledger connection.

What this is and is not (also stated in STAGE3_DESIGN.md, R4.2): an authorizer stops accidental and prompt-driven
writes through our code paths. It is not a security boundary against deliberately changed code, because agent and risk
code run as the same OS user, and any code can clear the authorizer. The hard boundary is a separate OS user, which is
not in this build.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

LEDGER_TABLES = frozenset({"account", "positions", "fills", "risk_decisions", "strategy_approvals", "kill_switch_resets"})

_DENY = sqlite3.SQLITE_DENY
_OK = sqlite3.SQLITE_OK

_WRITE_ACTIONS = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
_SCHEMA_ACTIONS = {
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_ALTER_TABLE,
    sqlite3.SQLITE_CREATE_TRIGGER,
    sqlite3.SQLITE_DROP_TRIGGER,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_DROP_VIEW,
}


def _agent_authorizer(action: int, arg1: str | None, arg2: str | None, dbname: str | None, source: str | None) -> int:
    if action in _WRITE_ACTIONS and arg1 in LEDGER_TABLES:
        return _DENY
    if action in _SCHEMA_ACTIONS:
        return _DENY
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return _DENY
    if action == sqlite3.SQLITE_PRAGMA:
        return _DENY  # pragmas can change journal and sync behaviour
    return _OK


def open_agent_connection(path: str | Path) -> sqlite3.Connection:
    """Read access to everything; writes to ledger tables refused. Opened read-only at the file level as well."""
    uri = f"file:{Path(path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
    conn.set_authorizer(_agent_authorizer)
    return conn


def open_pipeline_connection(path: str | Path) -> sqlite3.Connection:
    """Writable connection for the pipeline's own file. Ledger writes are refused by the authorizer, because
    the pipeline must never touch ledger tables even when it opens the ledger file."""
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.set_authorizer(_agent_authorizer)
    return conn


def open_risk_connection(path: str | Path) -> sqlite3.Connection:
    """The only writable ledger connection. Used by the risk process alone."""
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def record_fill(
    conn: sqlite3.Connection,
    *,
    ts: float,
    intent_id: int,
    symbol: str,
    side: str,
    qty: float,
    price: float,
    notional: float,
    fee: float,
    realized_pnl: float,
    new_cash: float,
    new_position_qty: float,
    new_avg_price: float,
    new_position_realized: float,
) -> int:
    """Write one fill, the position change, and the cash change in a single transaction.
    If any statement fails, nothing is written."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO fills (ts, intent_id, symbol, side, qty, price, notional, fee, realized_pnl) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, intent_id, symbol, side, qty, price, notional, fee, realized_pnl),
        )
        if cur.lastrowid is None:
            raise RuntimeError("fill insert returned no row id")
        fill_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO positions (symbol, qty, avg_price, realized_pnl, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET qty = excluded.qty, avg_price = excluded.avg_price, "
            "realized_pnl = excluded.realized_pnl, updated_at = excluded.updated_at",
            (symbol, new_position_qty, new_avg_price, new_position_realized, ts),
        )
        conn.execute("UPDATE account SET cash = ?, updated_at = ? WHERE id = 1", (new_cash, ts))
        conn.execute("COMMIT")
        return fill_id
    except Exception:
        conn.execute("ROLLBACK")
        raise

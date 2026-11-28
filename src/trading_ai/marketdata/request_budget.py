"""Kraken request budgets: a token bucket plus an optional daily cap, kept in a small SQLite file.

Two separate files are used, and they never share a bucket:
  * the PIPELINE budget (always on for the shadow pipeline), with a conservative policy;
  * the LIVE-FEED budget (off by default; enabled only by an explicit setting).

Each decision runs inside BEGIN IMMEDIATE, so two processes cannot both spend the last token.

Priorities within one bucket:
  core  BTC/ETH feeds. May spend any token.
  scan  universe scanning. May spend only above the policy's scan reserve, so a scan never takes core's tokens.

The capacity and refill rates are conservative assumptions, not Kraken's published public-endpoint limits. Kraken's
historical-data guide suggests about 1 second between OHLC and Depth calls (see STAGE3_DESIGN.md R5.3).
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

CORE = "core"
SCAN = "scan"
SECONDS_PER_DAY = 86400


@dataclass(frozen=True)
class BudgetPolicy:
    capacity: float = 10.0
    refill_per_s: float = 0.5
    scan_reserve: float = 5.0
    daily_cap: int | None = None  # requests per UTC day, None = no daily cap
    fail_open: bool = False  # True: if the budget file fails, the call proceeds (live feed). False: the call fails.


PIPELINE_POLICY = BudgetPolicy(capacity=4.0, refill_per_s=0.25, scan_reserve=2.0, daily_cap=10_000, fail_open=False)
LIVE_POLICY = BudgetPolicy(capacity=10.0, refill_per_s=0.5, scan_reserve=5.0, daily_cap=None, fail_open=True)


@dataclass(frozen=True)
class Grant:
    allowed: bool
    wait_s: float
    reason: str


def open_budget(path: str, policy: BudgetPolicy = PIPELINE_POLICY) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.execute("CREATE TABLE IF NOT EXISTS kraken_bucket (id INTEGER PRIMARY KEY CHECK (id = 1), "
                 "tokens REAL NOT NULL, updated REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS kraken_daily (day TEXT PRIMARY KEY, requests INTEGER NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO kraken_bucket (id, tokens, updated) VALUES (1, ?, 0)", (policy.capacity,))
    return conn


def acquire(conn: sqlite3.Connection, priority: str, policy: BudgetPolicy = PIPELINE_POLICY,
            now: Callable[[], float] = time.time) -> Grant:
    if priority not in (CORE, SCAN):
        raise ValueError(f"unknown priority {priority!r}")
    t = now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        tokens, updated = conn.execute("SELECT tokens, updated FROM kraken_bucket WHERE id = 1").fetchone()
        tokens = min(policy.capacity, tokens + max(0.0, t - updated) * policy.refill_per_s)
        needed = 1.0 if priority == CORE else 1.0 + policy.scan_reserve
        if tokens >= needed:
            day = time.strftime("%Y-%m-%d", time.gmtime(t))
            if policy.daily_cap is not None:
                used = conn.execute("SELECT requests FROM kraken_daily WHERE day = ?", (day,)).fetchone()
                if used is not None and used[0] >= policy.daily_cap:
                    conn.execute("UPDATE kraken_bucket SET tokens = ?, updated = ? WHERE id = 1", (tokens, t))
                    conn.execute("COMMIT")
                    return Grant(False, SECONDS_PER_DAY, "daily request cap reached")
                conn.execute("INSERT INTO kraken_daily (day, requests) VALUES (?, 1) "
                             "ON CONFLICT(day) DO UPDATE SET requests = requests + 1", (day,))
            conn.execute("UPDATE kraken_bucket SET tokens = ?, updated = ? WHERE id = 1", (tokens - 1.0, t))
            conn.execute("COMMIT")
            return Grant(True, 0.0, "ok")
        conn.execute("UPDATE kraken_bucket SET tokens = ?, updated = ? WHERE id = 1", (tokens, t))
        conn.execute("COMMIT")
        wait = (needed - tokens) / policy.refill_per_s
        reason = "scan held back to protect core feeds" if priority == SCAN else "bucket empty"
        return Grant(False, wait, reason)
    except Exception:
        conn.execute("ROLLBACK")
        raise

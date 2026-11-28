"""One GDELT limiter shared by every process and tool on this machine.

State lives in the pipeline database (table gdelt_limiter), and each decision is taken inside BEGIN IMMEDIATE, so two
processes cannot both pass the spacing check. Rules: at least 6 seconds between requests; a 429 pauses requests for 30
minutes; a self-imposed daily cap of 1,000 requests.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

MIN_INTERVAL_S = 6.0
BACKOFF_429_S = 30 * 60
DAILY_CAP = 1000


@dataclass(frozen=True)
class Grant:
    allowed: bool
    reason: str
    wait_s: float  # seconds until the next request could be allowed (0 when allowed now)


def _utc_day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def acquire(conn: sqlite3.Connection, now: Callable[[], float] = time.time) -> Grant:
    """Ask for permission to send one request. On success, the request is counted immediately."""
    t = now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        last, paused, day, count = conn.execute(
            "SELECT last_request_ts, paused_until, day, day_count FROM gdelt_limiter WHERE id = 1"
        ).fetchone()
        today = _utc_day(t)
        if day != today:
            day, count = today, 0
        if t < paused:
            conn.execute("COMMIT")
            return Grant(False, "paused after HTTP 429", paused - t)
        if count >= DAILY_CAP:
            conn.execute("COMMIT")
            return Grant(False, "daily cap reached", 0.0)
        if t - last < MIN_INTERVAL_S:
            conn.execute("COMMIT")
            return Grant(False, "too soon after the previous request", MIN_INTERVAL_S - (t - last))
        conn.execute(
            "UPDATE gdelt_limiter SET last_request_ts = ?, day = ?, day_count = ? WHERE id = 1",
            (t, day, count + 1),
        )
        conn.execute("COMMIT")
        return Grant(True, "ok", 0.0)
    except Exception:
        conn.execute("ROLLBACK")
        raise


def record_status(conn: sqlite3.Connection, status: int, now: Callable[[], float] = time.time) -> None:
    """Call after every response. A 429 starts the 30-minute pause for everyone sharing this file."""
    if status != 429:
        return
    t = now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE gdelt_limiter SET paused_until = ? WHERE id = 1", (t + BACKOFF_429_S,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

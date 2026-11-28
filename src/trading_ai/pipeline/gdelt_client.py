"""GDELT DOC 2.0 client for headline metadata.

Metadata only: title, URL, domain, language, seen time. Article pages are never fetched, and article text is never
stored or passed on. Every request first asks the shared limiter (store/gdelt_limiter.py), so every process on this
machine shares one spacing rule and one 429 pause.

Attribution (required by GDELT, shown on the dashboard): ATTRIBUTION below.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from trading_ai.pipeline.news import (
    STALE_AFTER_S,
    NewsItem,
    deduplicate,
    evidence_level,
    parse_artlist,
)
from trading_ai.store import gdelt_limiter

GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
ATTRIBUTION = "Source: GDELT Project (gdeltproject.org)"
QUERY = "(bitcoin OR ethereum OR solana OR xrp OR ripple) (crypto OR coin OR token OR blockchain OR price OR trading)"
MAX_RECORDS = 50
TIMESPAN = "6h"
MAX_BODY_BYTES = 2_000_000
TIMEOUT_S = 10.0


@dataclass(frozen=True)
class FetchResult:
    ok: bool
    reason: str
    items: tuple[NewsItem, ...]


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"non-finite number in GDELT response: {token}")


def _log(conn: sqlite3.Connection, ts: float, ok: bool, reason: str, count: int) -> None:
    conn.execute(
        "INSERT INTO news_fetch_log (ts, ok, reason, item_count) VALUES (?, ?, ?, ?)",
        (ts, 1 if ok else 0, reason[:200], count),
    )


def _store(conn: sqlite3.Connection, items: list[NewsItem], retrieved: float) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO news_items (url, title, domain, language, seen_utc, coin, retrieved_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(i.url, i.title, i.domain, i.language, i.seen_utc, i.coin, retrieved) for i in items],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


async def fetch_headlines(
    conn: sqlite3.Connection,
    client: httpx.AsyncClient,
    now: Callable[[], float] = time.time,
) -> FetchResult:
    """One metadata request, rate-limited across every process. Every outcome, including refusals, is logged."""
    grant = gdelt_limiter.acquire(conn, now=now)
    if not grant.allowed:
        _log(conn, now(), False, grant.reason, 0)
        return FetchResult(False, grant.reason, ())

    def fail(reason: str) -> FetchResult:
        _log(conn, now(), False, reason, 0)
        return FetchResult(False, reason, ())

    try:
        resp = await client.get(
            GDELT_DOC_URL,
            params={
                "query": QUERY,
                "mode": "artlist",
                "format": "json",
                "maxrecords": str(MAX_RECORDS),
                "timespan": TIMESPAN,
            },
            timeout=TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        return fail(f"request failed: {type(exc).__name__}")

    gdelt_limiter.record_status(conn, resp.status_code, now=now)
    if resp.status_code != 200:
        return fail(f"HTTP {resp.status_code}")
    if len(resp.content) > MAX_BODY_BYTES:
        return fail("response too large")
    try:
        payload = json.loads(resp.content, parse_constant=_reject_non_finite)
    except ValueError:
        return fail("invalid JSON")
    if not isinstance(payload, dict):
        return fail("unexpected JSON shape")

    items = deduplicate(parse_artlist(payload))
    stamp = now()
    _store(conn, items, stamp)
    _log(conn, stamp, True, "ok", len(items))
    return FetchResult(True, "ok", tuple(items))


def last_ok_ts(conn: sqlite3.Connection) -> float | None:
    row = conn.execute("SELECT MAX(ts) FROM news_fetch_log WHERE ok = 1").fetchone()
    return float(row[0]) if row and row[0] is not None else None


def load_recent(conn: sqlite3.Connection, since: float) -> list[NewsItem]:
    rows = conn.execute(
        "SELECT url, title, domain, language, seen_utc, coin FROM news_items WHERE seen_utc >= ? ORDER BY seen_utc",
        (since,),
    ).fetchall()
    return [NewsItem(url=r[0], title=r[1], domain=r[2], language=r[3], seen_utc=r[4], coin=r[5]) for r in rows]


def breakout_gate_items(conn: sqlite3.Connection, coin: str, now: float, demoted: set[str]) -> tuple[bool, str]:
    """Same gate as breakout_news_gate, but headlines the NEWS triage demoted do not count."""
    last = last_ok_ts(conn)
    if last is None or now - last > STALE_AFTER_S:
        return False, "news unavailable or stale"
    items = [i for i in load_recent(conn, now - STALE_AFTER_S) if i.url not in demoted]
    level = evidence_level(items, coin, now)
    if level == "none":
        return False, "no fresh coin-matched headline"
    return True, level


def breakout_news_gate(conn: sqlite3.Connection, coin: str, now: float) -> tuple[bool, str]:
    """A volume breakout needs a fresh, coin-matched headline. Blocked when news is unavailable or stale."""
    last = last_ok_ts(conn)
    if last is None or now - last > STALE_AFTER_S:
        return False, "news unavailable or stale"
    level = evidence_level(load_recent(conn, now - STALE_AFTER_S), coin, now)
    if level == "none":
        return False, "no fresh coin-matched headline"
    return True, level

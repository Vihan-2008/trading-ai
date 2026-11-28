"""Read-only status for the dashboard panel, and the weekly Discord summary text.

Reads go through the agent connection: the file is opened read-only and every write is refused by the authorizer.
The summary is built from counts only, with no model output in it. Nothing here is scheduled; the weekly message is
sent only when something calls send_weekly_summary.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from trading_ai.core.settings import Settings
from trading_ai.pipeline.gdelt_client import ATTRIBUTION
from trading_ai.store.guard import open_agent_connection

GDELT_LINK = "https://www.gdeltproject.org/"
MAX_DISCORD_CHARS = 1900


def _counts(conn: sqlite3.Connection, since: float) -> dict[str, int]:
    rows = conn.execute(
        "SELECT outcome, COUNT(*) FROM decision_journal WHERE ts >= ? GROUP BY outcome", (since,)
    ).fetchall()
    return {str(k): int(v) for k, v in rows}


def snapshot(path: str | Path, now: float | None = None) -> dict[str, Any]:
    """Counts and status for the dashboard. Returns available=False when the file does not exist yet."""
    stamp = time.time() if now is None else now
    base: dict[str, Any] = {"mode": "shadow", "trade_opening": "disabled", "attribution": ATTRIBUTION,
                            "attribution_link": GDELT_LINK}
    if not Path(path).exists():
        return {**base, "available": False}
    conn = open_agent_connection(path)
    try:
        day = _counts(conn, stamp - 86400)
        week = _counts(conn, stamp - 7 * 86400)
        last = conn.execute("SELECT ts, ok, reason, item_count FROM news_fetch_log ORDER BY id DESC LIMIT 1").fetchone()
        news_6h = conn.execute("SELECT COUNT(*) FROM news_items WHERE seen_utc >= ?", (stamp - 6 * 3600,)).fetchone()[0]
        state_row = conn.execute(
            "SELECT payload FROM decision_journal WHERE outcome = 'fresh_news_state' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        states_24h = [json.loads(r[0]).get("available") for r in conn.execute(
            "SELECT payload FROM decision_journal WHERE outcome = 'fresh_news_state' AND ts >= ?", (stamp - 86400,))]
    finally:
        conn.close()
    return {
        **base,
        "available": True,
        "last_24h": day,
        "last_7d": week,
        "news_items_6h": int(news_6h),
        "fresh_news_available": None if state_row is None else bool(json.loads(state_row[0]).get("available")),
        "fresh_news_unavailable_cycles_24h": sum(1 for v in states_24h if not v),
        "cycles_24h": len(states_24h),
        "last_news_fetch": None if last is None else {
            "ts": float(last[0]), "ok": bool(last[1]), "reason": str(last[2])[:200], "items": int(last[3]),
        },
    }


def top_rejections(path: str | Path, now: float | None = None, limit: int = 5) -> list[tuple[str, str, int]]:
    """Most common rejection reasons in the last 7 days: (stage, reason, count). Shows which rule blocks most entries."""
    import json

    stamp = time.time() if now is None else now
    conn = open_agent_connection(path)
    try:
        rows = conn.execute(
            "SELECT payload FROM decision_journal WHERE outcome = 'rejected' AND ts >= ?", (stamp - 7 * 86400,)
        ).fetchall()
    finally:
        conn.close()
    counts: dict[tuple[str, str], int] = {}
    for (payload,) in rows:
        data = json.loads(payload)
        key = (str(data.get("stage", "")), str(data.get("reason", data.get("binding", "")))[:80])
        counts[key] = counts.get(key, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    return [(stage, reason, n) for (stage, reason), n in ranked]


def weekly_text(path: str | Path, now: float | None = None) -> str:
    """Deterministic plain text, built from counts. Never longer than the Discord limit."""
    snap = snapshot(path, now)
    if not snap["available"]:
        return "Weekly pipeline summary (shadow): no pipeline database yet. Trade opening disabled.\n" + ATTRIBUTION
    week = snap["last_7d"]
    lines = [
        "Weekly pipeline summary (shadow, 7 days). Trade opening disabled; nothing was traded.",
        f"Would have opened: {week.get('shadow_would_open', 0)}",
        f"Blocked at the gate: {week.get('blocked', 0)}",
        f"Rejected earlier (scout, news, strategist): {week.get('rejected', 0)}",
        f"Skipped (universe status): {week.get('skipped', 0)}",
        f"Errors (isolated per symbol): {week.get('error', 0)}",
        f"Hypothetical (review incomplete, no fresh catalyst; tracked separately, never approved): "
        f"{week.get('hypothetical', 0)}",
        "Fresh news: " + ("UNAVAILABLE (no fresh free source; delayed news is background only)"
                          if snap.get("fresh_news_available") is False else
                          "available" if snap.get("fresh_news_available") else "not yet recorded"),
        "Top rejection reasons (7 days):",
        *[f"  {n} x {stage}: {reason}" for stage, reason, n in top_rejections(path, now)],
        ATTRIBUTION,
    ]
    return "\n".join(lines)[:MAX_DISCORD_CHARS]


async def send_weekly_summary(settings: Settings, path: str | Path, now: float | None = None) -> bool:
    """Send the weekly text through the existing alert channel. Call from a scheduler only when approved."""
    from trading_ai.supervisor.alerts import send_alert

    return await send_alert(settings, "pipeline-weekly", weekly_text(path, now), force=True)

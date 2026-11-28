"""Learning job: calibration reporting only. Inactive by default, and it never approves or changes anything.

It reports counts of shadow outcomes once the start conditions hold (30 shadow days and 200 scored decisions, from
learning.calibration_may_start). It writes nothing. Any change to a strategy, a threshold or a limit is a human decision
made through `trading-ai strategy approve`, and this module has no path to that.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from trading_ai.pipeline.learning import (
    DECISIONS_TO_START_CALIBRATION,
    SHADOW_DAYS_TO_START,
    calibration_may_start,
)

SCORED_OUTCOMES = ("shadow_would_open", "blocked")
SECONDS_PER_DAY = 86400.0


@dataclass(frozen=True)
class JobResult:
    status: str  # "inactive", "not_yet", or "ran"
    reason: str
    report: dict[str, Any] | None


def run(pipe: sqlite3.Connection, *, enabled: bool, now: float) -> JobResult:
    if not enabled:
        return JobResult("inactive", "learning job is disabled (default)", None)

    first = pipe.execute("SELECT MIN(ts) FROM decision_journal").fetchone()[0]
    shadow_days = 0.0 if first is None else max(0.0, (now - float(first)) / SECONDS_PER_DAY)
    placeholders = ",".join("?" for _ in SCORED_OUTCOMES)
    scored = int(pipe.execute(
        f"SELECT COUNT(*) FROM decision_journal WHERE outcome IN ({placeholders})", SCORED_OUTCOMES
    ).fetchone()[0])

    if not calibration_may_start(shadow_days, scored):
        return JobResult(
            "not_yet",
            f"{shadow_days:.1f} of {SHADOW_DAYS_TO_START} shadow days; "
            f"{scored} of {DECISIONS_TO_START_CALIBRATION} scored decisions",
            None,
        )

    counts = {
        str(outcome): int(n)
        for outcome, n in pipe.execute("SELECT outcome, COUNT(*) FROM decision_journal GROUP BY outcome").fetchall()
    }
    report = {
        "shadow_days": round(shadow_days, 1),
        "scored_decisions": scored,
        "outcome_counts": counts,
        "changes_applied": 0,  # calibration only; nothing is changed by this job
    }
    return JobResult("ran", "calibration report produced; no changes applied", report)

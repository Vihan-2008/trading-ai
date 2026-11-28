"""One daily LLM budget per provider, shared by every process on this host (orchestrator agents and the pipeline).

Each HTTP attempt, retries included, reserves its requests and an estimate of its tokens inside BEGIN IMMEDIATE.
After a response, the reservation is corrected to the real token count. A failed attempt keeps its estimate, which
errs on the side of counting more. The day rolls over at UTC midnight.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable

COMPLETION_ESTIMATE = 200  # tokens reserved for the model's answer before the response is known


def estimate_tokens(system: str, user: str) -> int:
    return (len(system) + len(user)) // 3 + 50 + COMPLETION_ESTIMATE


class SharedBudget:
    def __init__(self, path: str, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self._conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS llm_budget (day TEXT NOT NULL, provider TEXT NOT NULL, "
            "tokens INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, provider))"
        )

    def _day(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self._now()))

    def reserve(self, provider: str, est_tokens: int, cap_tokens: int, cap_requests: int) -> bool:
        day = self._day()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("INSERT OR IGNORE INTO llm_budget (day, provider) VALUES (?, ?)", (day, provider))
            tokens, requests = self._conn.execute(
                "SELECT tokens, requests FROM llm_budget WHERE day = ? AND provider = ?", (day, provider)
            ).fetchone()
            if tokens + est_tokens > cap_tokens or requests + 1 > cap_requests:
                self._conn.execute("COMMIT")
                return False
            self._conn.execute(
                "UPDATE llm_budget SET tokens = ?, requests = ? WHERE day = ? AND provider = ?",
                (tokens + est_tokens, requests + 1, day, provider),
            )
            self._conn.execute("COMMIT")
            return True
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def settle(self, provider: str, est_tokens: int, actual_tokens: int) -> None:
        """Replace the estimate with the actual token count for a successful attempt."""
        day = self._day()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "UPDATE llm_budget SET tokens = tokens + ? WHERE day = ? AND provider = ?",
                (int(actual_tokens) - int(est_tokens), day, provider),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def usage(self, provider: str) -> tuple[int, int]:
        row = self._conn.execute(
            "SELECT tokens, requests FROM llm_budget WHERE day = ? AND provider = ?", (self._day(), provider)
        ).fetchone()
        return (int(row[0]), int(row[1])) if row else (0, 0)

    def close(self) -> None:
        self._conn.close()

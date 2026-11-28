"""The research service: runs the Strategy Lab on a schedule and walks its findings through the gate.

A helper like forecast and smartmoney: it never pauses trading if it stops. It writes the Lab's own tables and,
for confirmed findings, order requests in the lab books that the ledger checks (research/live.py). If it stops,
the ledger closes the Lab's holdings after 3 bars.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from trading_ai.core.db import SessionFactory
from trading_ai.core.ops import beat, report_incident
from trading_ai.markets.fees import FeeSchedules
from trading_ai.research.cycle import Research
from trading_ai.risk.limits import RiskLimits

log = logging.getLogger(__name__)

SERVICE = "research"
STEP_SECONDS = 600.0
KEEPALIVE_SECONDS = 30.0


class ResearchService:
    def __init__(self, sf: SessionFactory, limits: RiskLimits, fees: FeeSchedules | None = None):
        self.sf = sf
        self.research = Research(sf, limits, fees)
        self._status: tuple[str, dict[str, Any]] = ("ok", {})

    async def step(self) -> dict[str, Any]:
        out = await self.research.step()
        live = out.get("live") or {}
        self._status = ("ok", {"ran": [r["family"] for r in out["ran"]],
                               "candidates": [r["candidate"] for r in out["ran"] if r.get("candidate")],
                               "checked": out["checked"], "promoted": live.get("promoted", []),
                               "demoted": live.get("demoted", []),
                               "orders": sum(len(o["orders"]) for o in live.get("orders", []))})
        return out

    async def run_forever(self) -> None:
        log.info("research service started (scheduled Strategy Lab runs; confirmed findings trade on paper)")
        keepalive = asyncio.create_task(self._keepalive())
        try:
            while True:
                try:
                    await self.step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # never die on one bad step
                    msg = f"{type(e).__name__}: {e}"[:500]
                    log.exception("research step failed")
                    await report_incident(self.sf, SERVICE, "warning", "research_step_error", msg)
                    self._status = ("degraded", {"error": msg[:200]})
                await asyncio.sleep(STEP_SECONDS)
        finally:
            keepalive.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await keepalive

    async def _keepalive(self) -> None:
        while True:
            status, info = self._status
            await beat(self.sf, SERVICE, status=status, info=info)
            await asyncio.sleep(KEEPALIVE_SECONDS)

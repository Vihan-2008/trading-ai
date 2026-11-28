"""Supervisor: spawns each service as its own OS process and keeps them healthy.

Deterministic recovery playbook (no AI involvement):
  * process exited            -> restart with exponential backoff
  * heartbeat stale           -> kill + restart
  * too many restarts / hour  -> stop restarting that service, pause trading, alert
  * market data stale         -> pause trading until fresh again
  * error rate above limit    -> pause trading until the window clears
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Incident, MarketSnapshot
from trading_ai.core.ops import (
    KILL_SWITCH,
    TRADING_PAUSED,
    beat,
    get_state,
    heartbeats,
    report_incident,
    set_state,
)
from trading_ai.core.settings import Settings
from trading_ai.core.timeutil import now_ts
from trading_ai.supervisor.alerts import send_alert

log = logging.getLogger(__name__)
SERVICE = "supervisor"
HEARTBEAT_SERVICES = {"marketdata", "risk", "orchestrator", "stocks", "forecast", "smartmoney", "research"}
# A crash loop in these never pauses trading: they are data/forecast helpers, and the ledger already
# defers anything that needs their output (no fresh price -> defer; no forecast -> "unavailable").
NON_CRITICAL = {"pipeline", "stocks", "forecast", "smartmoney", "research"}
PIPELINE_LOOP_EXITS = 3  # consecutive exits that count as a crash loop for the shadow pipeline


@dataclass
class Child:
    name: str
    proc: asyncio.subprocess.Process | None = None
    started_at: float = 0.0
    restarts: deque[float] = field(default_factory=deque)
    next_start: float = 0.0
    failures: int = 0
    disabled: bool = False
    loop_alerted: bool = False  # shadow pipeline only: one crash-loop alert per failure streak


class Supervisor:
    def __init__(
        self,
        settings: Settings,
        cfg: AppConfig,
        sf: SessionFactory,
        services: list[str] | None = None,
    ):
        self.settings = settings
        self.cfg = cfg
        self.sup = cfg.supervisor
        self.sf = sf
        names = list(services or self.sup.services)
        if cfg.pipeline.enabled and "pipeline" not in names:
            names.append("pipeline")  # the shadow pipeline runs only when its config flag is on
        self.children = {n: Child(n) for n in names}
        self._stopping = False

    def _pipeline_beat_ts(self) -> float | None:
        """The pipeline's heartbeat lives in pipeline.db (never in the live database). Read-only."""
        import sqlite3

        path = self.settings.pipeline_db_path
        if not path or not Path(path).exists():
            return None
        conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT ts FROM pipeline_heartbeat WHERE id = 1").fetchone()
            return float(row[0]) if row and row[0] else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def _env_for(self, name: str) -> dict[str, str]:
        env = dict(os.environ)
        env["TRADING_MODE"] = "paper"
        if name == "orchestrator" and self.settings.orchestrator_database_url:
            env["DATABASE_URL"] = self.settings.orchestrator_database_url
        return env

    async def start_child(self, ch: Child) -> None:
        ch.proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "trading_ai",
            "service",
            ch.name,
            env=self._env_for(ch.name),
        )
        ch.started_at = now_ts()
        log.info("started %s pid=%s", ch.name, ch.proc.pid)

    async def stop_child(self, ch: Child, timeout: float = 10) -> None:
        if ch.proc and ch.proc.returncode is None:
            ch.proc.terminate()
            try:
                await asyncio.wait_for(ch.proc.wait(), timeout)
            except TimeoutError:
                ch.proc.kill()
                await ch.proc.wait()

    async def _pause(self, reason: str, kind: str) -> None:
        async with self.sf() as s:
            st = await get_state(s, TRADING_PAUSED)
            if st and st.get("active"):
                return
            await set_state(
                s,
                TRADING_PAUSED,
                {"active": True, "reason": reason, "kind": kind, "ts": now_ts()},
                SERVICE,
            )
            await s.commit()
        await report_incident(self.sf, SERVICE, "error", kind, f"trading paused: {reason}")
        await send_alert(self.settings, f"pause:{kind}", f"Trading paused: {reason}")

    async def _unpause_if(self, kind: str) -> None:
        async with self.sf() as s:
            st = await get_state(s, TRADING_PAUSED)
            if st and st.get("active") and st.get("kind") == kind:
                await set_state(
                    s,
                    TRADING_PAUSED,
                    {"active": False, "resumed_from": kind, "ts": now_ts()},
                    SERVICE,
                )
                await s.commit()
                log.info("trading resumed (%s cleared)", kind)
                await send_alert(
                    self.settings, f"resume:{kind}", f"Trading resumed ({kind} cleared)"
                )

    async def check_children(self) -> None:
        now = now_ts()
        async with self.sf() as s:
            hbs = {h.service: h for h in await heartbeats(s)}
        for ch in self.children.values():
            if ch.disabled or self._stopping:
                continue
            running = ch.proc is not None and ch.proc.returncode is None
            if running and ch.name == "pipeline":
                beat_ts = self._pipeline_beat_ts()
                if (beat_ts is None or now - beat_ts >= self.sup.heartbeat_timeout_seconds) and (
                    now - ch.started_at >= self.sup.heartbeat_timeout_seconds
                ):
                    await report_incident(self.sf, SERVICE, "error", "heartbeat_stale",
                                          "pipeline heartbeat stale; restarting pipeline only")
                    await self.stop_child(ch)
                    running = False
            elif running and ch.name in HEARTBEAT_SERVICES:
                hb = hbs.get(ch.name)
                age_ok = now - ch.started_at < self.sup.heartbeat_timeout_seconds
                fresh = (
                    hb is not None
                    and hb.ts >= ch.started_at - 5
                    and now - hb.ts < self.sup.heartbeat_timeout_seconds
                )
                if not fresh and not age_ok:
                    await report_incident(
                        self.sf,
                        SERVICE,
                        "error",
                        "heartbeat_stale",
                        f"{ch.name} heartbeat stale; restarting",
                    )
                    await self.stop_child(ch)
                    running = False
            if running:
                if now - ch.started_at > 600:
                    ch.failures = 0
                    ch.loop_alerted = False  # a new streak may alert again
                continue
            if (
                ch.proc is not None
                and ch.proc.returncode is not None
                and ch.next_start <= ch.started_at
            ):
                await report_incident(
                    self.sf,
                    SERVICE,
                    "error",
                    "process_exit",
                    f"{ch.name} exited with code {ch.proc.returncode}",
                )
                ch.failures += 1
                ch.next_start = now + min(
                    300, self.sup.restart_backoff_seconds * 2 ** (ch.failures - 1)
                )
                if ch.name == "pipeline" and ch.failures >= PIPELINE_LOOP_EXITS and not ch.loop_alerted:
                    ch.loop_alerted = True  # one alert per streak; live trading is never paused for this
                    await send_alert(
                        self.settings, "pipeline-crash-loop",
                        f"Shadow pipeline is crash-looping: {ch.failures} exits in a row (last code "
                        f"{ch.proc.returncode}). Restarting with back-off. Live trading is not paused by this.",
                        force=True,
                    )
            if now < ch.next_start:
                continue
            while ch.restarts and now - ch.restarts[0] > 3600:
                ch.restarts.popleft()
            if len(ch.restarts) >= self.sup.max_restarts_per_hour:
                ch.disabled = True
                await report_incident(
                    self.sf,
                    SERVICE,
                    "critical",
                    "restart_limit",
                    f"{ch.name} restarted too often; giving up",
                )
                if ch.name not in NON_CRITICAL:  # helpers never pause trading; see NON_CRITICAL
                    await self._pause(f"{ch.name} keeps crashing", "restart_limit")
                else:
                    await send_alert(
                        self.settings, "pipeline-disabled",
                        f"Shadow pipeline DISABLED after {len(ch.restarts)} restarts in an hour. It stays off "
                        "until the app restarts. Live trading is not paused by this.",
                        force=True,
                    )
                continue
            if ch.proc is not None:
                ch.restarts.append(now)
            await self.start_child(ch)

    async def check_data_and_errors(self) -> None:
        now = now_ts()
        async with self.sf() as s:
            snaps = list((await s.execute(select(MarketSnapshot))).scalars())
            window = now - self.sup.error_window_minutes * 60
            n_err = (
                await s.execute(
                    select(func.count(Incident.id)).where(
                        Incident.ts >= window,
                        Incident.severity.in_(("error", "critical")),
                        Incident.service != SERVICE,
                    )
                )
            ).scalar() or 0
            ks = await get_state(s, KILL_SWITCH)
        stale_after = self.cfg.market_data.stale_after_seconds
        # Only the configured core feed decides the GLOBAL pause. Extra symbols (book assets, the crypto
        # universe) are refreshed in rotation; their staleness is handled per order by the ledger, which
        # defers anything whose own price is not fresh. One slow extra symbol must not halt every book.
        core = set(self.cfg.market_data.symbol_names)
        snaps = [m for m in snaps if m.symbol in core]
        if snaps:
            worst = max(now - m.ts for m in snaps)
            if worst > stale_after:
                await self._pause(f"market data stale ({worst:.0f}s old)", "stale_market_data")
            else:
                await self._unpause_if("stale_market_data")
        if n_err >= self.sup.error_threshold:
            await self._pause(
                f"{n_err} errors in {self.sup.error_window_minutes} min", "error_rate"
            )
        else:
            await self._unpause_if("error_rate")
        if ks and ks.get("active"):
            await send_alert(
                self.settings, "kill_switch", f"KILL SWITCH ACTIVE: {ks.get('reason')}"
            )

    async def run_forever(self) -> None:
        log.info("supervisor starting services: %s", ", ".join(self.children))
        await send_alert(self.settings, "startup", "Supervisor started", force=True)
        try:
            while True:
                try:
                    await self.check_children()
                    await self.check_data_and_errors()
                    await beat(
                        self.sf,
                        SERVICE,
                        info={
                            c.name: (
                                "disabled"
                                if c.disabled
                                else "running"
                                if c.proc and c.proc.returncode is None
                                else "down"
                            )
                            for c in self.children.values()
                        },
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("supervisor check failed")
                await asyncio.sleep(self.sup.check_seconds)
        finally:
            self._stopping = True
            await asyncio.gather(
                *(self.stop_child(c) for c in self.children.values()), return_exceptions=True
            )
            log.info("supervisor stopped all services")

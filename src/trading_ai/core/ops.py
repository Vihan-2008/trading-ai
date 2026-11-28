"""Shared operational helpers: heartbeats, incidents, system state flags."""

from __future__ import annotations

import logging
import os
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import AgentStatus, Heartbeat, Incident, SystemState
from trading_ai.core.timeutil import now_ts

log = logging.getLogger(__name__)

KILL_SWITCH = "kill_switch"  # written only by the risk engine / human CLI
TRADING_PAUSED = "trading_paused"  # written only by the supervisor / human CLI


async def beat(
    sf: SessionFactory, service: str, status: str = "ok", info: dict[str, Any] | None = None
) -> None:
    try:
        async with sf() as s:
            await upsert(
                s,
                Heartbeat,
                [
                    {
                        "service": service,
                        "ts": now_ts(),
                        "pid": os.getpid(),
                        "status": status,
                        "info": info,
                    }
                ],
                index_elements=["service"],
                update_cols=["ts", "pid", "status", "info"],
            )
            await s.commit()
    except Exception:  # heartbeat must never crash a service
        log.exception("heartbeat failed for %s", service)


async def set_agent_status(
    sf: SessionFactory,
    agent: str,
    status: str,
    *,
    task: str | None = None,
    symbol: str | None = None,
    strategy: str | None = None,
    ok: bool = False,
    error: str | None = None,
) -> None:
    """Record what one bot is doing. Never raises: status reporting must not break a bot.

    `ok=True` marks a successful operation. `error` increments the bot's error count.
    """
    try:
        now = now_ts()
        async with sf() as s:
            row = await s.get(AgentStatus, agent)
            if row is None:
                row = AgentStatus(agent=agent, status=status, error_count=0, updated_at=now)
                s.add(row)
            row.status = status
            row.current_task = task[:200] if task else None
            row.symbol = symbol
            if strategy is not None:
                row.strategy = strategy
            row.last_activity = now
            row.updated_at = now
            if ok:
                row.last_success = now
            if error is not None:
                row.error_count = (row.error_count or 0) + 1
                row.last_error = error[:300]
            await s.commit()
    except Exception:
        log.exception("could not record agent status for %s", agent)


async def report_incident(
    sf: SessionFactory,
    service: str,
    severity: str,
    kind: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> int | None:
    log.log(
        logging.ERROR if severity in ("error", "critical") else logging.WARNING,
        "incident %s/%s: %s",
        kind,
        severity,
        message,
    )
    try:
        async with sf() as s:
            inc = Incident(
                ts=now_ts(),
                service=service,
                severity=severity,
                kind=kind,
                message=message[:4000],
                details=details,
                resolved=False,
            )
            s.add(inc)
            await s.commit()
            return inc.id
    except Exception:
        log.exception("could not record incident")
        return None


async def get_state(s: AsyncSession, key: str) -> dict[str, Any] | None:
    row = await s.get(SystemState, key)
    return dict(row.value) if row else None


async def set_state(s: AsyncSession, key: str, value: dict[str, Any], by: str) -> None:
    await upsert(
        s,
        SystemState,
        [{"key": key, "value": value, "updated_at": now_ts(), "updated_by": by}],
        index_elements=["key"],
        update_cols=["value", "updated_at", "updated_by"],
    )


async def flag_active(s: AsyncSession, key: str) -> bool:
    st = await get_state(s, key)
    return bool(st and st.get("active"))


async def heartbeats(s: AsyncSession) -> list[Heartbeat]:
    return list((await s.execute(select(Heartbeat))).scalars())

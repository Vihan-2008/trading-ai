"""Shared agent plumbing: LLM calls with schema validation and run auditing."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import AgentRun
from trading_ai.core.timeutil import now_ts, utc_day
from trading_ai.llm.grok import LLMClient, LLMResponse, LLMUnavailable

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

SYSTEM_PREAMBLE = (
    "You are an analysis component inside a PAPER-trading research system (no real money). "
    "You only provide advisory analysis. You cannot place trades or change risk limits. "
    "Be calibrated and concise; never claim certainty about future prices. "
    "Respond with a single JSON object matching the requested schema and nothing else."
)


@dataclass
class AgentContext:
    cfg: AppConfig
    sf: SessionFactory
    llm: LLMClient


@dataclass
class LLMResult:
    parsed: BaseModel | None
    response: LLMResponse | None
    error: str | None


async def ask_llm(
    ctx: AgentContext, schema: type[T], task: str, data: dict[str, Any]
) -> tuple[T | None, LLMResponse | None, str | None]:
    import json

    system = SYSTEM_PREAMBLE + "\nJSON schema:\n" + json.dumps(schema.model_json_schema())
    user = task + "\n\nDATA:\n" + json.dumps(data, default=str)
    try:
        resp = await ctx.llm.complete_json(system, user)
    except LLMUnavailable as e:
        return None, None, str(e)
    try:
        return schema.model_validate(resp.content), resp, None
    except ValidationError as e:
        return None, resp, f"schema validation failed: {e.error_count()} errors"


async def record_run(
    ctx: AgentContext,
    agent: str,
    output: BaseModel | dict[str, Any] | None,
    resp: LLMResponse | None = None,
    error: str | None = None,
    ok: bool = True,
) -> None:
    out = output.model_dump() if isinstance(output, BaseModel) else output
    try:
        async with ctx.sf() as s:
            s.add(
                AgentRun(
                    ts=now_ts(),
                    agent=agent,
                    used_llm=resp is not None and not resp.cached,
                    model=resp.model if resp else None,
                    prompt_tokens=resp.prompt_tokens if resp else 0,
                    completion_tokens=resp.completion_tokens if resp else 0,
                    latency_ms=resp.latency_ms if resp else 0,
                    ok=ok,
                    output=out,
                    error=error,
                )
            )
            await s.commit()
    except Exception:
        log.exception("failed to record agent run for %s", agent)


def usage_provider(sf: SessionFactory) -> Any:
    async def _usage() -> tuple[int, int]:
        import calendar
        import time

        day_start = calendar.timegm(time.strptime(utc_day(now_ts()), "%Y-%m-%d"))
        async with sf() as s:
            row = (
                await s.execute(
                    select(
                        func.coalesce(
                            func.sum(AgentRun.prompt_tokens + AgentRun.completion_tokens), 0
                        ),
                        func.count(AgentRun.id),
                    ).where(AgentRun.ts >= day_start, AgentRun.used_llm.is_(True))
                )
            ).one()
            return int(row[0]), int(row[1])

    return _usage

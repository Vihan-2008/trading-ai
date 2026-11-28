"""One model call for one desk role, with budget, bounded retries, backup provider and validation.

Failure handling (documented behaviour, recorded on the agent step):
  missing_credentials -> no call; backup provider if configured, else role fallback
  budget_exhausted    -> no call; role fallback (new AI-dependent exposure is deferred by the Lead)
  timeout / network   -> charged at the reserved worst case; retried up to attempts_per_call
  rate_limited (429)  -> reservation released; waits Retry-After (capped) and retries
  server (5xx)        -> reservation released; retried with backoff
  auth / bad_request  -> reservation released; no retry; backup provider if configured
  malformed / invalid -> charged at measured usage; retried once more, then backup / fallback
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from trading_ai.core.config import DeskConfig
from trading_ai.desk.budget import Budget, BudgetExhausted, actual_cost, estimate_cost
from trading_ai.llm.grok import LLMClient, LLMUnavailable
from trading_ai.llm.xai import XAIClient, XAIError

log = logging.getLogger(__name__)


@dataclass
class CallOutcome:
    data: dict[str, Any] | None
    status: str  # ok | unavailable
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    fallback_reason: str | None = None  # why the primary did not produce the output
    used_backup: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    search_calls: int = 0
    cost: float = 0.0
    latency_ms: int = 0
    citations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def schema_for(model: type[BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


class ModelCaller:
    def __init__(self, cfg: DeskConfig, budget: Budget, xai: XAIClient | None,
                 backup: LLMClient | None = None, sleep: Any = asyncio.sleep) -> None:
        self.cfg = cfg
        self.budget = budget
        self.xai = xai
        self.backup = backup
        self._sleep = sleep

    async def call(self, *, decision_id: int, role: str, seq: int, effort: str, system: str, user: str,
                   schema: type[BaseModel], web_search: bool = False,
                   allowed_domains: list[str] | None = None) -> CallOutcome:
        rc = self.cfg.roles[role]
        out = CallOutcome(None, "unavailable", provider="xai", model=rc.model, effort=effort)
        if not self.cfg.enabled:
            out.fallback_reason = "desk disabled in config"
            return out
        if self.xai is None or not self.xai.configured:
            out.fallback_reason = "missing_credentials: XAI_API_KEY not set"
            return await self._backup(out, decision_id, role, seq, system, user, schema, web_search)

        searches = self.cfg.estimated_searches_per_news_call if web_search else 0
        est = estimate_cost(self.cfg, rc.model, len(system) + len(user), rc.max_output_tokens, searches)
        for attempt in range(self.cfg.attempts_per_call):
            key = f"d{decision_id}:{role}:{seq}:a{attempt}"
            try:
                res_ = await self.budget.reserve(key, decision_id=decision_id, role=role, provider="xai",
                                                 model=rc.model, effort=effort, est_cost=est)
                key = res_.key
            except BudgetExhausted as e:
                out.fallback_reason = f"budget_exhausted: {e}"
                return out  # no backup either: the budget covers the desk, not one provider
            try:
                res = await asyncio.wait_for(
                    self.xai.respond(model=rc.model, effort=effort, system=system, user=user,
                                     schema=schema_for(schema), schema_name=f"{role}_output",
                                     web_search=web_search, allowed_domains=allowed_domains,
                                     max_output_tokens=rc.max_output_tokens),
                    timeout=rc.timeout_seconds,
                )
            except TimeoutError:
                await self.budget.charge_estimate(key)
                out.errors.append(f"a{attempt}: timeout after {rc.timeout_seconds:.0f}s")
                continue
            except XAIError as e:
                out.errors.append(f"a{attempt}: {e.kind}")
                if e.kind in ("timeout", "network", "malformed"):
                    await self.budget.charge_estimate(key)
                    continue
                await self.budget.release(key)
                if e.kind == "rate_limited":
                    await self._sleep(min(30.0, e.retry_after or 2.0 * 2**attempt))
                    continue
                if e.kind == "server":
                    await self._sleep(min(15.0, 1.5 * 2**attempt))
                    continue
                if e.kind == "malformed":
                    continue  # (charged below: an HTTP 200 is billed even when unusable)
                out.fallback_reason = f"{e.kind}: {e}"
                return await self._backup(out, decision_id, role, seq, system, user, schema, web_search)
            cost = actual_cost(self.cfg, rc.model, res.input_tokens, res.cached_tokens, res.output_tokens,
                               res.search_calls)
            await self.budget.settle(key, cost=cost, prompt_tokens=res.input_tokens,
                                     completion_tokens=res.output_tokens, search_calls=res.search_calls)
            out.prompt_tokens += res.input_tokens
            out.completion_tokens += res.output_tokens
            out.search_calls += res.search_calls
            out.cost += cost
            out.latency_ms += res.latency_ms
            out.citations = res.citations
            try:
                parsed = schema.model_validate(res.data or {})
            except ValidationError as e:
                out.errors.append(f"a{attempt}: schema validation failed ({e.error_count()} errors)")
                continue
            out.data, out.status, out.model = parsed.model_dump(), "ok", res.model or rc.model
            return out
        out.fallback_reason = "; ".join(out.errors) or "no attempt succeeded"
        return await self._backup(out, decision_id, role, seq, system, user, schema, web_search)

    async def _backup(self, out: CallOutcome, decision_id: int, role: str, seq: int, system: str, user: str,
                      schema: type[BaseModel], web_search: bool) -> CallOutcome:
        if self.backup is None or not self.backup.enabled or web_search:
            return out
        try:
            r = await self.backup.complete_json(
                system + "\nJSON schema:\n" + json.dumps(schema_for(schema)), user)
            parsed = schema.model_validate(r.content)
        except (LLMUnavailable, ValidationError) as e:
            out.errors.append(f"backup {self.backup.provider}: {type(e).__name__}")
            return out
        out.data, out.status, out.used_backup = parsed.model_dump(), "ok", True
        out.provider, out.model, out.effort = self.backup.provider, r.model, None
        out.prompt_tokens += r.prompt_tokens
        out.completion_tokens += r.completion_tokens
        return out

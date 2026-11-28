"""OpenAI-compatible LLM client (Groq, Gemini, xAI Grok, ...) with budget, cache, retries
and a circuit breaker.

Any failure raises LLMUnavailable; callers must fall back to deterministic rules.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

from trading_ai.core.config import LLMConfig

log = logging.getLogger(__name__)

UsageProvider = Callable[[], Awaitable[tuple[int, int]]]  # -> (tokens_today, requests_today)
RETRYABLE = (429, 500, 502, 503, 504)


class LLMUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class LLMResponse:
    content: dict[str, Any]
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    cached: bool = False


def _reject_non_finite(name: str) -> Any:
    raise ValueError(f"non-finite number {name} is not allowed in model output")


def extract_json(text: str | None) -> dict[str, Any]:
    if not text:
        raise ValueError("empty response")
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    elif not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in response")
        text = text[start : end + 1]
    # json.loads accepts NaN and Infinity by default; model output must never carry them.
    obj = json.loads(text, parse_constant=_reject_non_finite)
    if not isinstance(obj, dict):
        raise ValueError("response JSON is not an object")
    return obj


class LLMClient:
    def __init__(
        self,
        api_key: SecretStr | None,
        base_url: str,
        model: str,
        cfg: LLMConfig,
        usage_provider: UsageProvider | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        provider: str = "xai",
        label: str = "",
        extra_params: dict[str, Any] | None = None,
        shared_budget: Any = None,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.provider = provider
        self.label = label or provider
        self.cfg = cfg
        self._usage = usage_provider
        self._shared = shared_budget  # llm/budget_store.SharedBudget: one daily budget across processes
        self._extra = dict(extra_params or {})
        self._plain = False  # set once the provider rejects response_format/extra params
        self._client = httpx.AsyncClient(
            base_url=base_url or "http://invalid.local",
            timeout=cfg.timeout_seconds,
            transport=transport,
        )
        self._failures = 0
        self._open_until = 0.0
        self._cache: dict[str, tuple[float, LLMResponse]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled and self._api_key and self._api_key.get_secret_value())

    @property
    def circuit_open(self) -> bool:
        return time.monotonic() < self._open_until

    async def close(self) -> None:
        await self._client.aclose()

    def _record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.cfg.circuit_breaker_failures:
            self._open_until = time.monotonic() + self.cfg.circuit_breaker_cooldown_seconds
            log.warning(
                "LLM circuit breaker opened for %ss", self.cfg.circuit_breaker_cooldown_seconds
            )

    def _payload(self, system: str, user: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": self.cfg.temperature,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if not self._plain:
            payload["response_format"] = {"type": "json_object"}
            payload.update(self._extra)
        return payload

    async def list_models(self) -> list[str]:
        if not self.enabled:
            raise LLMUnavailable("no API key configured")
        assert self._api_key is not None
        resp = await self._client.get(
            "models", headers={"Authorization": f"Bearer {self._api_key.get_secret_value()}"}
        )
        resp.raise_for_status()
        return sorted(str(m.get("id")) for m in resp.json().get("data", []))

    async def complete_json(self, system: str, user: str) -> LLMResponse:
        if not self.enabled:
            raise LLMUnavailable("LLM disabled or no API key configured")
        if self.circuit_open:
            raise LLMUnavailable("circuit breaker open")
        key = hashlib.sha256(f"{self.model}\n{system}\n{user}".encode()).hexdigest()
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            r = hit[1]
            return LLMResponse(r.content, r.model, 0, 0, 0, cached=True)
        if self._usage:
            tokens, requests = await self._usage()
            if tokens >= self.cfg.daily_token_budget or requests >= self.cfg.max_requests_per_day:
                raise LLMUnavailable("daily LLM budget exhausted")

        assert self._api_key is not None
        headers = {"Authorization": f"Bearer {self._api_key.get_secret_value()}"}
        last_err: Exception | None = None
        downgraded = False
        attempt = 0
        while attempt < 3:
            t0 = time.monotonic()
            reserved = 0
            if self._shared is not None:
                from trading_ai.llm.budget_store import estimate_tokens

                reserved = estimate_tokens(system, user)
                if not self._shared.reserve(self.provider, reserved, self.cfg.daily_token_budget,
                                            self.cfg.max_requests_per_day):
                    raise LLMUnavailable("shared daily LLM budget exhausted")  # retries are counted here too
            try:
                resp = await self._client.post(
                    "chat/completions", json=self._payload(system, user), headers=headers
                )
                if resp.status_code in RETRYABLE:
                    raise httpx.HTTPStatusError(
                        f"retryable {resp.status_code}", request=resp.request, response=resp
                    )
                if resp.status_code == 400 and not self._plain and not downgraded:
                    # Some providers/models reject response_format or extra params: retry plain.
                    log.info("%s rejected optional params; retrying without them", self.label)
                    self._plain = True
                    downgraded = True
                    continue
                resp.raise_for_status()
                data = resp.json()
                content = extract_json(data["choices"][0]["message"].get("content"))
                usage = data.get("usage") or {}
                out = LLMResponse(
                    content=content,
                    model=str(data.get("model", self.model)),
                    prompt_tokens=int(usage.get("prompt_tokens", 0)),
                    completion_tokens=int(usage.get("completion_tokens", 0)),
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
                self._failures = 0
                if self._shared is not None:
                    self._shared.settle(self.provider, reserved, out.prompt_tokens + out.completion_tokens)
                self._cache[key] = (time.monotonic() + self.cfg.cache_ttl_seconds, out)
                return out
            except httpx.HTTPStatusError as e:
                last_err = e
                if e.response is not None and e.response.status_code not in RETRYABLE:
                    break  # non-retryable (e.g. 400/401/404)
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as e:
                last_err = e
            attempt += 1
            if attempt < 3:
                await asyncio.sleep(min(8.0, 0.5 * 2**attempt))
        self._record_failure()
        msg = type(last_err).__name__ if last_err else "unknown"
        if isinstance(last_err, httpx.HTTPStatusError) and last_err.response is not None:
            msg += f" status={last_err.response.status_code}"
        raise LLMUnavailable(f"{self.label} request failed: {msg}")


# Backwards-compatible name used in earlier code and tests.
GrokClient = LLMClient

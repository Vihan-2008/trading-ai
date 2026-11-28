from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from trading_ai.core.config import LLMConfig
from trading_ai.llm.grok import GrokClient, LLMUnavailable, extract_json

CFG = LLMConfig(circuit_breaker_failures=2, circuit_breaker_cooldown_seconds=60)


def ok_handler(content: str):  # type: ignore[no-untyped-def]
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(
            200,
            json={
                "model": "grok-test",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    return handler


def client(handler, cfg: LLMConfig = CFG, usage=None) -> GrokClient:  # type: ignore[no-untyped-def]
    return GrokClient(
        SecretStr("test-key"),
        "https://api.x.ai/v1",
        "grok-test",
        cfg,
        usage,
        transport=httpx.MockTransport(handler),
    )


def test_extract_json_variants() -> None:
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 2}\n```') == {"a": 2}
    assert extract_json('Sure! {"a": 3} hope that helps') == {"a": 3}
    with pytest.raises(ValueError):
        extract_json("no json here")


async def test_success_and_cache() -> None:
    c = client(ok_handler(json.dumps({"x": 1})))
    r = await c.complete_json("sys", "user")
    assert r.content == {"x": 1} and r.prompt_tokens == 10 and not r.cached
    r2 = await c.complete_json("sys", "user")
    assert r2.cached
    await c.close()


async def test_disabled_without_key() -> None:
    c = GrokClient(None, "https://api.x.ai/v1", "m", CFG)
    assert not c.enabled
    with pytest.raises(LLMUnavailable):
        await c.complete_json("s", "u")
    await c.close()


async def test_circuit_breaker_opens() -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"error": "bad key"})

    c = client(handler)
    for i in range(2):
        with pytest.raises(LLMUnavailable):
            await c.complete_json("s", f"u{i}")
    assert c.circuit_open
    n = calls["n"]
    with pytest.raises(LLMUnavailable, match="circuit"):
        await c.complete_json("s", "u-new")
    assert calls["n"] == n  # no request made while open
    await c.close()


async def test_budget_enforced() -> None:
    async def usage() -> tuple[int, int]:
        return (10**9, 0)

    c = client(ok_handler("{}"), usage=usage)
    with pytest.raises(LLMUnavailable, match="budget"):
        await c.complete_json("s", "u")
    await c.close()


async def test_garbage_response_is_unavailable() -> None:
    c = client(ok_handler("I refuse to output JSON"))
    with pytest.raises(LLMUnavailable):
        await c.complete_json("s", "u")
    await c.close()

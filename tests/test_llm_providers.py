from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from trading_ai.core.config import LLMConfig
from trading_ai.core.logging import redact
from trading_ai.core.settings import Settings
from trading_ai.llm.grok import LLMClient
from trading_ai.llm.providers import PRESETS, resolve_llm

CFG = LLMConfig()


def settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_no_provider_means_rules_only() -> None:
    r = resolve_llm(settings())
    assert r.provider == "" and r.api_key is None


def test_groq_preset() -> None:
    r = resolve_llm(settings(llm_provider="groq", llm_api_key="gsk_FAKEKEYFORTESTS1"))
    assert r.provider == "groq" and r.free
    assert r.base_url == PRESETS["groq"].base_url
    assert r.model == PRESETS["groq"].model
    assert r.api_key is not None and r.api_key.get_secret_value() == "gsk_FAKEKEYFORTESTS1"


def test_gemini_preset_and_model_override_drops_extras() -> None:
    r = resolve_llm(settings(llm_provider="gemini", llm_api_key="k", llm_model="gemini-x"))
    assert r.model == "gemini-x" and r.extra == {} and r.free


def test_legacy_xai_key_still_works() -> None:
    r = resolve_llm(settings(xai_api_key="xai-legacy"))
    assert r.provider == "xai" and not r.free
    assert r.api_key is not None and r.api_key.get_secret_value() == "xai-legacy"


def test_unknown_and_incomplete_custom_rejected() -> None:
    with pytest.raises(ValueError):
        resolve_llm(settings(llm_provider="nope", llm_api_key="k"))
    with pytest.raises(ValueError):
        resolve_llm(settings(llm_provider="custom", llm_api_key="k"))


def test_new_key_formats_are_redacted() -> None:
    assert "gsk_" not in redact("key gsk_FAKEKEYFORTESTS1")
    assert "AIzaSy" not in redact("AIzaSyFAKEKEYFORTESTS1234")


async def test_downgrades_when_provider_rejects_response_format() -> None:
    seen: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        if "response_format" in body or "reasoning_effort" in body:
            return httpx.Response(400, json={"error": "unsupported parameter"})
        return httpx.Response(
            200,
            json={
                "model": "m",
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    c = LLMClient(
        SecretStr("k"),
        "https://api.groq.com/openai/v1",
        "m",
        CFG,
        None,
        transport=httpx.MockTransport(handler),
        provider="groq",
        label="Groq",
        extra_params={"reasoning_effort": "low"},
    )
    r = await c.complete_json("s", "u")
    assert r.content == {"ok": True}
    assert "response_format" in seen[0] and "reasoning_effort" in seen[0]
    assert "response_format" not in seen[-1]
    # later calls go straight to the plain request
    seen.clear()
    await c.complete_json("s", "u2")
    assert len(seen) == 1 and "response_format" not in seen[0]
    await c.close()


async def test_base_url_with_path_is_respected() -> None:
    urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        urls.append(str(req.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    c = LLMClient(
        SecretStr("k"),
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "g",
        CFG,
        None,
        transport=httpx.MockTransport(handler),
        provider="gemini",
    )
    await c.complete_json("s", "u")
    assert urls[0] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    await c.close()


def test_ollama_preset_runs_without_a_real_key() -> None:
    r = resolve_llm(settings(llm_provider="ollama"))
    assert r.provider == "ollama" and r.free
    assert r.base_url == "http://127.0.0.1:11434/v1"
    client = LLMClient(
        r.api_key, r.base_url, r.model, CFG, provider=r.provider, label=r.label
    )
    assert client.enabled  # the client needs a non-empty key; Ollama ignores its value

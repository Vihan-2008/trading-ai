"""LLM provider presets. All use the OpenAI-compatible chat-completions API.

Free options (limits change; check the provider's console):
  groq    - free API key at console.groq.com; limits per model, shown in the console (unverified here)
  gemini  - free API key at aistudio.google.com; per-model daily limits shown in AI Studio (unverified here)
Local (no account, no card; needs an Ollama server running on this machine or the server):
  ollama  - http://127.0.0.1:11434; pull a model first, e.g. `ollama pull qwen2.5:3b`
Paid:
  xai     - Grok, console.x.ai
custom    - any OpenAI-compatible endpoint (set LLM_BASE_URL and LLM_MODEL)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import SecretStr

from trading_ai.core.settings import Settings


@dataclass(frozen=True)
class Preset:
    label: str
    base_url: str
    model: str
    free: bool
    extra: dict[str, Any] = field(default_factory=dict)


PRESETS: dict[str, Preset] = {
    "groq": Preset(
        "Groq",
        "https://api.groq.com/openai/v1",
        "openai/gpt-oss-20b",
        True,
        {"reasoning_effort": "low"},
    ),
    "gemini": Preset(
        "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-flash-latest",
        True,
    ),
    "xai": Preset("xAI Grok", "https://api.x.ai/v1", "grok-4", False),
    # Ollama ignores the API key, but the client only runs with a non-empty one.
    "ollama": Preset("Ollama (local)", "http://127.0.0.1:11434/v1", "qwen2.5:3b", True),
}
OLLAMA_PLACEHOLDER_KEY = "ollama"


@dataclass(frozen=True)
class LLMSettings:
    provider: str  # "" when no AI model is configured
    label: str
    api_key: SecretStr | None
    base_url: str
    model: str
    extra: dict[str, Any]
    free: bool


def resolve_llm(s: Settings) -> LLMSettings:
    provider = (s.llm_provider or "").strip().lower()
    if not provider:
        provider = "xai" if s.xai_api_key else ""
    if provider and provider not in PRESETS and provider != "custom":
        raise ValueError(
            f"unknown LLM_PROVIDER {provider!r}; use groq, gemini, xai, ollama or custom"
        )

    if provider == "custom":
        if not (s.llm_base_url and s.llm_model):
            raise ValueError("LLM_PROVIDER=custom needs LLM_BASE_URL and LLM_MODEL")
        return LLMSettings(
            "custom", "Custom", s.llm_api_key, s.llm_base_url, s.llm_model, {}, False
        )
    if not provider:
        return LLMSettings("", "None", None, "", "", {}, True)

    p = PRESETS[provider]
    key = s.llm_api_key or (s.xai_api_key if provider == "xai" else None)
    if key is None and provider == "ollama":
        key = SecretStr(OLLAMA_PLACEHOLDER_KEY)
    model = s.llm_model or (s.grok_model if provider == "xai" else p.model)
    base = s.llm_base_url or (s.xai_base_url if provider == "xai" else p.base_url)
    # provider-specific extras only make sense for the preset's default model
    extra = p.extra if not s.llm_model else {}
    return LLMSettings(provider, p.label, key, base, model, dict(extra), p.free)

"""Environment-based settings. Secrets live only in environment variables / .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Only "paper" is a valid value. Anything else fails validation at startup.
    trading_mode: Literal["paper"] = "paper"

    database_url: str = "sqlite+aiosqlite:///./data/trading_ai.db"
    orchestrator_database_url: str | None = None
    agent_db_role: str | None = None

    # AI model provider: groq (free), gemini (free), xai (paid Grok), custom, or empty = rules only.
    llm_provider: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_base_url: str | None = None

    # Legacy xAI settings (still honoured when LLM_PROVIDER is empty or "xai").
    xai_api_key: SecretStr | None = None
    # Free Gemini key, used only by the SKEPTIC reviewer (separate from the primary model).
    gemini_api_key: SecretStr | None = None
    xai_base_url: str = "https://api.x.ai/v1"
    grok_model: str = "grok-4"

    app_config_path: Path = PROJECT_ROOT / "config" / "app.yaml"
    risk_limits_path: Path = PROJECT_ROOT / "config" / "risk_limits.yaml"

    alert_webhook_url: SecretStr | None = None
    # Stage 3 pipeline database, read-only for the dashboard panel. Unset means the panel reports "not configured".
    pipeline_db_path: str | None = None
    # Shared Kraken request budget file (all processes on this host) and the SHADOW risk file (never the live one).
    kraken_pipeline_budget_db_path: str | None = None  # pipeline's own budget file (KRAKEN_PIPELINE_BUDGET_DB_PATH)
    live_feed_budget: bool = False  # LIVE_FEED_BUDGET: off by default; the live BTC/ETH feed is unchanged unless true
    kraken_live_budget_db_path: str | None = None  # separate file, used only when live_feed_budget is true
    # Shared daily LLM budget file. Every process that calls the LLM must use the same file.
    llm_budget_db_path: str | None = None
    shadow_limits_path: Path = PROJECT_ROOT / "config" / "shadow_risk_limits.yaml"
    fee_schedules_path: Path = PROJECT_ROOT / "config" / "fee_schedules.yaml"
    # Where the Kronos evaluation decided forecasts may influence decisions (see docs/KRONOS_EVAL.md).
    forecast_policy_path: Path = PROJECT_ROOT / "config" / "forecast_policy.json"
    # Gemini model for SKEPTIC. Name not confirmed against the current official list; see design R5.6.
    gemini_model: str = "gemini-3.6-flash"
    # Free news keys (no card). Keys are secrets: never logged, never printed, redacted from every error.
    alpha_vantage_api_key: SecretStr | None = None
    newsdata_api_key: SecretStr | None = None
    # US stock data (Tiingo free tier: end-of-day + IEX quotes). Never logged; sent only as a header.
    tiingo_api_key: SecretStr | None = None
    # The SEC asks automated clients to name themselves with a contact email ("Jane Doe jane@example.com").
    # The owner's own contact, entered with set-secrets.ps1; 13F holdings are not read without it.
    sec_user_agent: str | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    log_level: str = "INFO"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    # Required whenever the dashboard is reachable from outside localhost.
    dashboard_user: str = "admin"
    dashboard_password: SecretStr | None = None
    # Preferred: an Argon2id hash of the password, base64-encoded (see `trading-ai hash-password`).
    dashboard_password_hash_b64: SecretStr | None = None

    @field_validator(
        "xai_api_key",
        "llm_api_key",
        "gemini_api_key",
        "alpha_vantage_api_key",
        "newsdata_api_key",
        "tiingo_api_key",
        "alert_webhook_url",
        "telegram_bot_token",
        "dashboard_password",
        "dashboard_password_hash_b64",
        mode="before",
    )
    @classmethod
    def _empty_secret_is_none(cls, v: object) -> object:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @field_validator(
        "orchestrator_database_url",
        "agent_db_role",
        "telegram_chat_id",
        "llm_provider",
        "llm_model",
        "llm_base_url",
        mode="before",
    )
    @classmethod
    def _empty_str_is_none(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

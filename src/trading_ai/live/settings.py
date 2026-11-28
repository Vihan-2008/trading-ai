"""Where the executor finds its files. Separate from core/settings.py on purpose: the main app has no live field at all.

Read from LIVE_* environment variables only (no .env file), so nothing from the main app's .env leaks in.
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class LiveSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LIVE_", env_file=None, extra="ignore")

    # Effective caps: a root-owned file on the server, mounted read-only into the executor container only.
    limits_path: Path = Path("/etc/trading-ai/live/live_limits.yaml")
    # Broker keys, one file per market, from Phase 3. This build reads nothing from here.
    secrets_dir: Path = Path("/etc/trading-ai/live/secrets")
    # The private journal: real-money state lives here and nowhere else. Only the executor container mounts it.
    journal_path: Path = Path("/var/lib/trading-ai-live/journal.db")
    # One-time sell code secrets, one file per live book (docs/LIVE_TRADING_DESIGN.md, section 5.6). In the executor's
    # private state volume, next to the journal: only this container mounts it, and `set-sell-code` must write it.
    sell_code_dir: Path = Path("/var/lib/trading-ai-live/sell-codes")
    # The main database, read for paper fills and written only for the read-only live_view_* projection.
    database_url: str = "sqlite+aiosqlite:///./data/trading_ai.db"
    # The commit the executor image was built from (set at build time); an arming record is bound to it.
    image_commit: str = "unknown"
    loop_seconds: float = 15.0

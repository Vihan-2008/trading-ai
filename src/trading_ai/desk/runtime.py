"""Build and run the desk (orchestrator process)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.ops import report_incident
from trading_ai.core.settings import Settings
from trading_ai.core.timeutil import now_ts
from trading_ai.desk.budget import Budget
from trading_ai.desk.caller import ModelCaller
from trading_ai.desk.runner import Desk
from trading_ai.desk.scheduler import Scheduler
from trading_ai.llm.xai import XAIClient, XAIError
from trading_ai.markets.fees import FeeSchedules

log = logging.getLogger(__name__)
DESK_MODELS_STATE = "desk_models"


def load_policy(path: Path | None) -> dict[str, Any] | None:
    if path is None or not Path(path).exists():
        return None
    try:
        return dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


async def validate_models(sf: SessionFactory, cfg: AppConfig, xai: XAIClient) -> dict[str, Any]:
    """Check every configured role model against the key's model list. Recorded for the dashboard."""
    wanted = sorted({r.model for r in cfg.desk.roles.values()})
    state: dict[str, Any] = {"checked_at": now_ts(), "wanted": wanted,
                             "efforts": {k: [r.effort, r.escalation_effort] for k, r in cfg.desk.roles.items()}}
    if cfg.desk.provider == "grok_bot":
        from trading_ai.desk.grokbot import connection_state

        state.update(provider="grok_bot", **await connection_state(sf))
    elif not xai.configured:
        state.update(status="unverified", reason="XAI_API_KEY not set: the desk runs on deterministic fallbacks")
    else:
        try:
            have = await xai.list_models()
            missing = [m for m in wanted if m not in have]
            state.update(status="ok" if not missing else "missing_models", missing=missing, available=have[:40])
            if missing:
                await report_incident(sf, "orchestrator", "error", "desk_model_missing",
                                      f"configured models not available to this key: {missing}")
        except XAIError as e:
            state.update(status="error", reason=f"{e.kind}: could not list models")
    from trading_ai.core.ops import beat

    await beat(sf, "orchestrator", status="ok", info={"desk_models": state})
    return state


def build_desk(settings: Settings, cfg: AppConfig, sf: SessionFactory, fees: FeeSchedules,
               hard: dict[str, Any], policy_path: Path | None) -> tuple[Scheduler, XAIClient]:
    xai = XAIClient(settings.xai_api_key, base_url=cfg.desk.base_url, timeout_s=600, max_retries=0)
    backup = None
    if cfg.desk.backup_provider and (settings.llm_provider or "").lower() == cfg.desk.backup_provider:
        from trading_ai.cli import build_llm_client

        backup = build_llm_client(settings, cfg)
    caller = ModelCaller(cfg.desk, Budget(cfg.desk, sf), xai, backup)
    bot = None
    if cfg.desk.provider == "grok_bot":
        from trading_ai.desk.grokbot import GrokBotProvider

        bot = GrokBotProvider(sf, max_reviews_per_day=cfg.desk.grok_bot_max_reviews_per_day,
                              deadline_trading_s=cfg.desk.grok_bot_deadline_trading_minutes * 60,
                              deadline_investing_s=cfg.desk.grok_bot_deadline_investing_minutes * 60,
                              max_reviews_per_week=cfg.desk.grok_bot_max_reviews_per_week,
                              batch_s=cfg.desk.grok_bot_batch_minutes * 60)
    desk = Desk(cfg, sf, caller, forecast_policy=load_policy(policy_path), bot=bot)
    return Scheduler(cfg, sf, desk, hard, fees), xai


async def run_desk(settings: Settings, cfg: AppConfig, sf: SessionFactory, fees: FeeSchedules,
                   hard: dict[str, Any], policy_path: Path | None) -> None:
    sched, xai = build_desk(settings, cfg, sf, fees, hard, policy_path)
    try:
        state = await validate_models(sf, cfg, xai)
        sched.stats["desk_models"] = state
        log.info("desk models: %s", state.get("status"))
        await sched.run_forever()
    finally:
        await xai.close()

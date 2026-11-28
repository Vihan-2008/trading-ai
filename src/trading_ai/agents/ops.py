"""Agent 6 — Ops / Incident Analyst. Explains incidents; recovery itself is done by the
deterministic supervisor playbook. Suggestions are advisory and stored on the incident."""

from __future__ import annotations

from sqlalchemy import select

from trading_ai.agents.base import AgentContext, ask_llm, record_run
from trading_ai.agents.schemas import LLMIncidentAnalysis
from trading_ai.core.models import Incident

NAME = "ops"

RULES: dict[str, tuple[str, str]] = {
    "market_data_error": (
        "monitor",
        "Exchange/public API or network issue; service retries with backoff.",
    ),
    "candle_gap": (
        "monitor",
        "Missing candles, usually from downtime; indicators recover after warmup.",
    ),
    "process_exit": ("restart_service", "A service crashed; supervisor restarts it automatically."),
    "heartbeat_stale": ("restart_service", "A service stopped reporting; supervisor restarts it."),
    "kill_switch": (
        "investigate_manually",
        "Max drawdown breached. Manual review and reset required.",
    ),
    "stale_market_data": ("pause_trading", "No fresh quotes; trading paused until data recovers."),
    "error_rate": ("pause_trading", "Too many errors; trading paused until the error rate drops."),
}


def rule_analysis(inc: Incident) -> dict[str, str]:
    action, why = RULES.get(inc.kind, ("investigate_manually", "Unclassified incident."))
    return {
        "probable_cause": why,
        "suggested_action": action,
        "explanation": why,
        "source": "rules",
    }


async def run(ctx: AgentContext, use_llm: bool, limit: int = 5) -> int:
    async with ctx.sf() as s:
        incs = list(
            (
                await s.execute(
                    select(Incident)
                    .where(
                        Incident.analysis.is_(None), Incident.severity.in_(("error", "critical"))
                    )
                    .order_by(Incident.id.desc())
                    .limit(limit)
                )
            ).scalars()
        )
    if not incs:
        await record_run(ctx, NAME, {"status": "idle", "message": "No incidents to analyse"})
        return 0
    done = 0
    for inc in incs:
        analysis = rule_analysis(inc)
        resp = err = None
        if use_llm:
            parsed, resp, err = await ask_llm(
                ctx,
                LLMIncidentAnalysis,
                "Analyse this incident from an automated paper-trading system and suggest one "
                "action from the allowed list. Keep it short.",
                {
                    "service": inc.service,
                    "kind": inc.kind,
                    "severity": inc.severity,
                    "message": inc.message[:1500],
                    "details": inc.details,
                },
            )
            if parsed:
                analysis = {**parsed.model_dump(), "source": "llm"}
        async with ctx.sf() as s:
            row = await s.get(Incident, inc.id)
            if row is not None:
                row.analysis = analysis
                await s.commit()
        await record_run(ctx, NAME, {"incident_id": inc.id, **analysis}, resp, err)
        done += 1
    return done

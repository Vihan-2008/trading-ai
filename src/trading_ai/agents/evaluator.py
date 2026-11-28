"""Agent 4 — Performance Evaluator. Metrics in Python; optional Grok commentary."""

from __future__ import annotations

from typing import Any

import numpy as np
from sqlalchemy import func, select

from trading_ai.agents.base import AgentContext, ask_llm, record_run
from trading_ai.agents.schemas import EvaluationReport, LLMCommentary
from trading_ai.core.models import Evaluation, FillRow, PortfolioSnapshot, StrategyVersion
from trading_ai.core.timeutil import now_ts
from trading_ai.evaluation.metrics import compute_metrics

NAME = "evaluator"
DISCLAIMER = "Past paper-trading results do not predict future returns."


async def compute_live_metrics(ctx: AgentContext, since: float | None = None) -> dict[str, Any]:
    async with ctx.sf() as s:
        q = select(PortfolioSnapshot.ts, PortfolioSnapshot.equity).order_by(PortfolioSnapshot.ts)
        if since:
            q = q.where(PortfolioSnapshot.ts >= since)
        rows = (await s.execute(q)).all()
        fq = select(FillRow)
        if since:
            fq = fq.where(FillRow.ts >= since)
        fills = list((await s.execute(fq)).scalars())
        n_fills = (await s.execute(select(func.count(FillRow.id)))).scalar() or 0
    eq = np.array([r[1] for r in rows], dtype=float)
    span = (rows[-1][0] - rows[0][0]) if len(rows) > 1 else 0.0
    snaps_per_year = (len(rows) - 1) / span * 31_536_000 if span > 0 else 1.0
    sells = [f.realized_pnl for f in fills if f.side == "sell"]
    m = compute_metrics(eq, snaps_per_year, sells, sum(f.fee for f in fills), len(fills))
    m["total_fills_all_time"] = int(n_fills)
    m["span_hours"] = round(span / 3600, 2)
    return m


async def run(ctx: AgentContext, use_llm: bool) -> EvaluationReport:
    now = now_ts()
    m24 = await compute_live_metrics(ctx, now - 86400)
    m_all = await compute_live_metrics(ctx)
    async with ctx.sf() as s:
        champ = (
            await s.execute(select(StrategyVersion).where(StrategyVersion.status == "champion"))
        ).scalar()
    metrics = {
        "last_24h": m24,
        "all_time": m_all,
        "champion": {"id": champ.id, "strategy": champ.strategy_name} if champ else None,
    }
    commentary = DISCLAIMER
    resp = err = None
    if use_llm and m_all.get("bars", 0) > 10:
        parsed, resp, err = await ask_llm(
            ctx,
            LLMCommentary,
            "Write a short, sober evaluation of this paper-trading performance. Point out "
            "weaknesses and whether the sample is too small to judge. Do not promise profits.",
            metrics,
        )
        if parsed:
            commentary = parsed.commentary + "\n\n" + DISCLAIMER
    report = EvaluationReport(metrics=metrics, commentary=commentary)
    async with ctx.sf() as s:
        s.add(
            Evaluation(
                ts=now,
                scope="live",
                strategy_version_id=champ.id if champ else None,
                metrics=metrics,
                commentary=commentary,
            )
        )
        await s.commit()
    await record_run(ctx, NAME, report, resp, err)
    return report

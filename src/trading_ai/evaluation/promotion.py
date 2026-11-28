"""Champion/challenger lifecycle and automatic rollback.

- Challengers are "shadow traded" by replaying them on market data that arrived
  AFTER they were created (true out-of-sample), alongside the champion on the same bars.
- Promotion requires preset thresholds; optionally a human approval step.
- Rollback reinstates the previous champion if the new one degrades after promotion.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.backtest.engine import BacktestParams, align, run_backtest
from trading_ai.backtest.walkforward import within
from trading_ai.core.config import EvaluationConfig
from trading_ai.core.models import PortfolioSnapshot, StrategyVersion
from trading_ai.core.timeutil import now_ts
from trading_ai.risk.limits import RiskLimits
from trading_ai.strategies import registry
from trading_ai.strategies.base import Candles, build_strategy

log = logging.getLogger(__name__)


@dataclass
class LifecycleAction:
    action: str  # promoted | pending_approval | rejected | rolled_back | none
    version_id: int | None
    details: dict[str, Any]


def _first_index_after(ts: np.ndarray, t: float) -> int:
    return int(np.searchsorted(ts, t, side="right"))


def forward_metrics(
    version: StrategyVersion,
    since_ts: float,
    candles: dict[str, Candles],
    limits: RiskLimits,
    bp: BacktestParams,
) -> dict[str, Any] | None:
    ts, _ = align(candles)
    start = _first_index_after(ts, since_ts)
    if len(ts) - start < 3:
        return None
    strat = build_strategy(version.strategy_name, version.params)
    return run_backtest(strat, candles, limits, bp, start).metrics


async def review_challengers(
    s: AsyncSession,
    candles: dict[str, Candles],
    limits: RiskLimits,
    bp: BacktestParams,
    cfg: EvaluationConfig,
) -> list[LifecycleAction]:
    champ = await registry.get_champion(s)
    if champ is None:
        return []
    actions: list[LifecycleAction] = []
    now = now_ts()
    for ch in await registry.list_versions(s, (registry.CHALLENGER,)):
        age_h = (now - ch.created_at) / 3600
        if age_h < cfg.shadow_min_hours:
            continue
        mc = forward_metrics(ch, ch.created_at, candles, limits, bp)
        mh = forward_metrics(champ, ch.created_at, candles, limits, bp)
        if mc is None or mh is None:
            continue
        details = {"challenger": mc, "champion": mh, "shadow_hours": round(age_h, 1)}
        better = (
            mc["sharpe"] >= mh["sharpe"] + cfg.min_sharpe_improvement
            and mc["n_trades"] >= cfg.shadow_min_trades
            and within(mc["max_drawdown"], max(mh["max_drawdown"] * cfg.max_drawdown_tolerance, 0.02))
        )
        if better:
            if cfg.require_human_approval:
                await registry.set_status(
                    s,
                    ch.id,
                    registry.PENDING_APPROVAL,
                    "passed shadow test; awaiting human approval",
                    "evaluator",
                )
                actions.append(LifecycleAction("pending_approval", ch.id, details))
            else:
                await registry.promote(s, ch.id, "passed shadow test", "evaluator")
                actions.append(LifecycleAction("promoted", ch.id, details))
        elif age_h > cfg.shadow_max_days * 24:
            await registry.set_status(
                s,
                ch.id,
                registry.REJECTED,
                "did not beat champion within shadow window",
                "evaluator",
            )
            actions.append(LifecycleAction("rejected", ch.id, details))
    return actions


async def check_rollback(
    s: AsyncSession,
    candles: dict[str, Candles],
    limits: RiskLimits,
    bp: BacktestParams,
    cfg: EvaluationConfig,
) -> LifecycleAction:
    champ = await registry.get_champion(s)
    if champ is None or champ.replaced_version_id is None or champ.promoted_at is None:
        return LifecycleAction("none", None, {})
    hours = (now_ts() - champ.promoted_at) / 3600

    # Trigger 1: live paper drawdown since promotion (checked at any age)
    snaps = list(
        (
            await s.execute(
                select(PortfolioSnapshot.equity)
                .where(PortfolioSnapshot.ts >= champ.promoted_at)
                .order_by(PortfolioSnapshot.ts)
            )
        ).scalars()
    )
    if len(snaps) >= 2:
        eq = np.array(snaps, dtype=float)
        peak = np.maximum.accumulate(eq)
        dd = float(1 - eq[-1] / peak[-1])
        if dd >= cfg.rollback_drawdown_pct:
            prev = await registry.rollback(
                s,
                f"live drawdown {dd:.2%} since promotion >= {cfg.rollback_drawdown_pct:.2%}",
                "evaluator",
            )
            return LifecycleAction("rolled_back", prev.id if prev else None, {"drawdown": dd})

    # Trigger 2: previous champion clearly better on the same post-promotion bars
    if hours >= cfg.rollback_min_hours:
        prev = await s.get(StrategyVersion, champ.replaced_version_id)
        if prev is not None:
            mc = forward_metrics(champ, champ.promoted_at, candles, limits, bp)
            mp = forward_metrics(prev, champ.promoted_at, candles, limits, bp)
            if (
                mc
                and mp
                and mp["sharpe"] >= mc["sharpe"] + 2 * cfg.min_sharpe_improvement
                and mc["total_return"] < 0
            ):
                reinstated = await registry.rollback(
                    s, "previous champion outperformed since promotion", "evaluator"
                )
                return LifecycleAction(
                    "rolled_back",
                    reinstated.id if reinstated else None,
                    {"current": mc, "previous": mp},
                )
    return LifecycleAction("none", champ.id, {})

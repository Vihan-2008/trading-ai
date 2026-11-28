"""Agent 5 — Strategy Researcher.

Grok (or a deterministic fallback search) proposes parameter sets within each strategy's
declared bounds. Every proposal is walk-forward tested against the champion; only
proposals that pass become *challengers*, which then must also pass live shadow testing.
"""

from __future__ import annotations

import random
from typing import Any

from trading_ai.agents.base import AgentContext, ask_llm, record_run
from trading_ai.agents.schemas import LLMProposals, ResearchReport
from trading_ai.backtest.engine import BacktestParams
from trading_ai.backtest.walkforward import compare
from trading_ai.core.models import StrategyVersion
from trading_ai.core.timeutil import now_ts, utc_day
from trading_ai.strategies import registry
from trading_ai.strategies.base import STRATEGIES, Candles, build_strategy, params_hash

NAME = "researcher"


def fallback_proposals(
    champion: StrategyVersion, n: int, seed: str
) -> list[tuple[str, dict[str, Any], str]]:
    rng = random.Random(seed)  # deterministic per day
    out: list[tuple[str, dict[str, Any], str]] = []
    cls = STRATEGIES[champion.strategy_name]
    attempts = 0
    while len(out) < n and attempts < 50:
        attempts += 1
        if rng.random() < 0.25:
            name = rng.choice(sorted(STRATEGIES))
            base = STRATEGIES[name].default_params()
        else:
            name, base = champion.strategy_name, dict(champion.params)
        cls = STRATEGIES[name]
        params = {}
        for spec in cls.param_specs:
            v = float(base[spec.name]) * rng.uniform(0.75, 1.25)
            v = min(max(v, spec.low), spec.high)
            params[spec.name] = int(round(v)) if spec.kind == "int" else round(v, 4)
        try:
            cls.validate_params(params)
        except ValueError:
            continue
        out.append((name, params, "fallback local perturbation search"))
    return out


async def run(
    ctx: AgentContext,
    candles: dict[str, Candles],
    limits: Any,
    champion: StrategyVersion,
    recent_metrics: dict[str, Any],
    regime_summary: dict[str, Any],
) -> ResearchReport | None:
    ev = ctx.cfg.evaluation
    n_bars = min((len(c) for c in candles.values()), default=0)
    if n_bars < ev.min_history_bars:
        await record_run(ctx, NAME, {"skipped": f"need {ev.min_history_bars} bars, have {n_bars}"})
        return None

    async with ctx.sf() as s:
        active = await registry.list_versions(s, (registry.CHALLENGER, registry.PENDING_APPROVAL))
    slots = ev.max_challengers - len(active)
    if slots <= 0:
        await record_run(ctx, NAME, {"skipped": "challenger slots full"})
        return None

    catalog = {
        name: {
            "description": cls.description,
            "params": [
                {
                    "name": p.name,
                    "type": p.kind,
                    "min": p.low,
                    "max": p.high,
                    "default": p.default,
                    "description": p.description,
                }
                for p in cls.param_specs
            ],
        }
        for name, cls in STRATEGIES.items()
    }
    parsed, resp, err = await ask_llm(
        ctx,
        LLMProposals,
        f"Propose up to {min(3, slots + 1)} alternative strategy parameter sets that might be more "
        "robust than the champion across market regimes. Stay strictly within parameter bounds. "
        "Prefer simple, robust changes over curve-fitting. Every proposal will be backtested "
        "out-of-sample and shadow-tested before any use.",
        {
            "champion": {"strategy": champion.strategy_name, "params": champion.params},
            "recent_paper_metrics": recent_metrics,
            "market_regimes": regime_summary,
            "strategies": catalog,
        },
    )
    source = "llm"
    proposals: list[tuple[str, dict[str, Any], str]]
    if parsed and parsed.proposals:
        proposals = [(p.strategy_name, dict(p.params), p.rationale) for p in parsed.proposals]
    else:
        source = "fallback_search"
        proposals = fallback_proposals(champion, 3, f"{utc_day(now_ts())}:{champion.id}")

    bp = BacktestParams(
        starting_cash=ctx.cfg.portfolio.starting_cash,
        fee_bps=ctx.cfg.execution.taker_fee_bps,
        slippage_bps=ctx.cfg.execution.extra_slippage_bps + 3,  # pessimistic
        rebalance_threshold=ctx.cfg.strategy.rebalance_threshold,
        bars_per_year=ctx.cfg.market_data.bars_per_year,
    )
    champ_strat = build_strategy(champion.strategy_name, champion.params)
    created: list[int] = []
    rejected: list[dict[str, Any]] = []
    for name, params, rationale in proposals:
        if len(created) >= slots:
            break
        try:
            cand = build_strategy(name, params)
        except ValueError as e:
            rejected.append({"strategy": name, "params": params, "reason": f"invalid: {e}"})
            continue
        if params_hash(name, cand.params) == champion.params_hash:
            rejected.append({"strategy": name, "params": params, "reason": "same as champion"})
            continue
        cmp_ = compare(
            cand,
            champ_strat,
            candles,
            limits,
            bp,
            folds=ev.walk_forward_folds,
            min_sharpe_improvement=ev.min_sharpe_improvement,
            max_drawdown_tolerance=ev.max_drawdown_tolerance,
            min_trades=ev.min_trades_backtest,
        )
        if not cmp_.accepted:
            rejected.append(
                {"strategy": name, "params": cand.params, "reason": "; ".join(cmp_.reasons)}
            )
            continue
        async with ctx.sf() as s:
            v, is_new = await registry.create_version(
                s,
                name,
                cand.params,
                status=registry.CHALLENGER,
                created_by=NAME,
                parent_id=champion.id,
                notes=rationale[:1000],
                backtest=cmp_.as_dict(),
            )
            await s.commit()
        if is_new:
            created.append(v.id)
        else:
            rejected.append(
                {"strategy": name, "params": cand.params, "reason": f"already tested as v{v.id}"}
            )

    report = ResearchReport(
        considered=len(proposals),
        created_challengers=created,
        rejected=rejected,
        source=source,
        notes="Backtest/shadow success does not guarantee future profitability.",
    )
    await record_run(ctx, NAME, report, resp, err)
    return report

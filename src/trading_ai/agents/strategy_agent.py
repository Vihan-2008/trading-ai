"""Agent 3 — Strategy / Signal agent. Deterministic: champion strategy x AI risk multipliers.

AI multipliers are clamped to [0, 1], so AI input can only shrink exposure.
The result is an order INTENT; the independent risk engine decides what (if anything) happens.
"""

from __future__ import annotations

from trading_ai.agents.base import AgentContext, record_run
from trading_ai.agents.schemas import StrategyDecision
from trading_ai.core.db import insert_ignore
from trading_ai.core.models import OrderIntent, StrategyVersion
from trading_ai.core.timeutil import now_ts
from trading_ai.strategies.base import Candles, build_strategy

NAME = "strategy"


def combine(strategy_weight: float, regime_mult: float, sentiment_mult: float) -> float:
    r = min(max(regime_mult, 0.0), 1.0)
    m = min(max(sentiment_mult, 0.0), 1.0)
    return max(0.0, min(strategy_weight, strategy_weight * r * m))


async def run(
    ctx: AgentContext,
    champion: StrategyVersion,
    symbol: str,
    c: Candles,
    regime_mult: float,
    sentiment_mult: float,
    current_weight: float,
) -> StrategyDecision | None:
    if len(c) == 0:
        return None
    strat = build_strategy(champion.strategy_name, champion.params)
    w = float(strat.target_weights(c, ctx.cfg.market_data.bars_per_year)[-1])
    final = combine(w, regime_mult, sentiment_mult)
    candle_ts = float(c.ts[-1])
    thr = ctx.cfg.strategy.rebalance_threshold
    needs_trade = abs(final - current_weight) >= thr or (final == 0.0 and current_weight > 1e-6)
    submitted = False
    reason = "no rebalance needed"
    if needs_trade:
        async with ctx.sf() as s:
            submitted = await insert_ignore(
                s,
                OrderIntent,
                {
                    "created_at": now_ts(),
                    "symbol": symbol,
                    "target_weight": final,
                    "strategy_version_id": champion.id,
                    "idempotency_key": f"v{champion.id}:{symbol}:{int(candle_ts)}",
                    "reason": {
                        "strategy_weight": w,
                        "regime_mult": regime_mult,
                        "sentiment_mult": sentiment_mult,
                        "current_weight": current_weight,
                    },
                    "status": "pending",
                },
                ["idempotency_key"],
            )
            await s.commit()
        reason = "intent submitted" if submitted else "intent already submitted for this candle"
    d = StrategyDecision(
        symbol=symbol,
        strategy_version_id=champion.id,
        candle_ts=candle_ts,
        strategy_weight=w,
        regime_multiplier=regime_mult,
        sentiment_multiplier=sentiment_mult,
        final_weight=final,
        current_weight=current_weight,
        submitted=submitted,
        reason=reason,
    )
    await record_run(ctx, NAME, d)
    return d

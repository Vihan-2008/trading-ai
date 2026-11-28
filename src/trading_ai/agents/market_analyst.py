"""Agent 1 — Market Analyst. Rules compute the regime; Grok may only make it MORE cautious."""

from __future__ import annotations

import numpy as np

from trading_ai.agents.base import AgentContext, ask_llm, record_run
from trading_ai.agents.schemas import LLMMarketReview, MarketAssessment, Regime
from trading_ai.core.timeutil import now_ts
from trading_ai.strategies.base import Candles
from trading_ai.strategies.indicators import ema, realized_vol

NAME = "market_analyst"
HIGH_VOL = 1.2  # annualized
TREND_THRESHOLD = 0.5
RULE_MULTIPLIER: dict[str, float] = {
    "volatile": 0.5,
    "trending_down": 0.75,
    "ranging": 0.9,
    "trending_up": 1.0,
    "unknown": 0.5,
}


def rules_assessment(symbol: str, c: Candles, bars_per_year: float) -> MarketAssessment:
    if len(c) < 60:
        return MarketAssessment(
            symbol=symbol,
            regime="unknown",
            volatility_ann=0.0,
            trend_strength=0.0,
            risk_multiplier=0.5,
            commentary="insufficient history",
            ts=now_ts(),
        )
    vol_series = realized_vol(c.close, min(96, len(c) - 1), bars_per_year)
    vol = float(vol_series[-1]) if np.isfinite(vol_series[-1]) else 0.0
    fast, slow = ema(c.close, 12)[-1], ema(c.close, 48)[-1]
    per_bar_vol = vol / np.sqrt(bars_per_year) if vol > 0 else 1e-9
    strength = float((fast - slow) / slow / (per_bar_vol * np.sqrt(48)))
    regime: Regime
    if vol > HIGH_VOL:
        regime = "volatile"
    elif strength > TREND_THRESHOLD:
        regime = "trending_up"
    elif strength < -TREND_THRESHOLD:
        regime = "trending_down"
    else:
        regime = "ranging"
    return MarketAssessment(
        symbol=symbol,
        regime=regime,
        volatility_ann=vol,
        trend_strength=strength,
        risk_multiplier=RULE_MULTIPLIER[regime],
        ts=now_ts(),
    )


async def run(ctx: AgentContext, symbol: str, c: Candles, use_llm: bool) -> MarketAssessment:
    a = rules_assessment(symbol, c, ctx.cfg.market_data.bars_per_year)
    resp = err = None
    if use_llm and a.regime != "unknown":
        closes = c.close[-48:]
        review, resp, err = await ask_llm(
            ctx,
            LLMMarketReview,
            f"Review the rules-based market regime for {symbol}. You may lower risk_multiplier "
            "if you see additional risk; it can never exceed the rules value.",
            {
                "symbol": symbol,
                "rules": a.model_dump(),
                "recent_closes": [round(float(x), 2) for x in closes],
                "interval_minutes": ctx.cfg.market_data.candle_interval_minutes,
            },
        )
        if review is not None:
            a = a.model_copy(
                update={
                    "risk_multiplier": min(a.risk_multiplier, review.risk_multiplier),
                    "commentary": review.commentary,
                    "source": "rules+llm",
                }
            )
    await record_run(ctx, NAME, a, resp, err)
    return a

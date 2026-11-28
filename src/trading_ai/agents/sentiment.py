"""Agent 2 — Sentiment Analyst (AI model). Output can only reduce position size, never increase it."""

from __future__ import annotations

from trading_ai.agents.base import AgentContext, ask_llm, record_run
from trading_ai.agents.schemas import LLMSentiment, SentimentReport
from trading_ai.core.timeutil import iso, now_ts

NAME = "sentiment"


def multiplier_for(score: float, confidence: float) -> float:
    if confidence < 0.4:
        return 1.0
    if score <= -0.5:
        return 0.5
    if score <= -0.2:
        return 0.8
    return 1.0


def neutral(symbol: str, why: str, status: str = "fallback") -> SentimentReport:
    return SentimentReport(symbol=symbol, summary=why, status=status, ts=now_ts())


async def run(ctx: AgentContext, symbol: str, recent_return_24h: float | None) -> SentimentReport:
    if not ctx.llm.enabled:
        # No AI model configured: stay neutral (never changes position sizes) and say so.
        report = neutral(symbol, "Off: needs an AI model key (e.g. free Groq)", status="off")
        await record_run(ctx, NAME, report)
        return report
    parsed, resp, err = await ask_llm(
        ctx,
        LLMSentiment,
        f"Assess current crypto market sentiment for {symbol} from news and social discussion "
        "you are aware of. If you lack recent information, say so and use low confidence. "
        "score: -1 very bearish .. +1 very bullish.",
        {"symbol": symbol, "as_of_utc": iso(now_ts()), "recent_return_24h": recent_return_24h},
    )
    if parsed is None:
        report = neutral(symbol, f"neutral fallback ({err})")
    else:
        report = SentimentReport(
            symbol=symbol,
            score=parsed.score,
            confidence=parsed.confidence,
            summary=parsed.summary,
            risk_multiplier=multiplier_for(parsed.score, parsed.confidence),
            source="llm",
            ts=now_ts(),
        )
    await record_run(ctx, NAME, report, resp, err)
    return report

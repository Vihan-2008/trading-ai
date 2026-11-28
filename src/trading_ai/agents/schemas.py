"""Strict output schemas. Any LLM output that fails validation is discarded."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Regime = Literal["trending_up", "trending_down", "ranging", "volatile", "unknown"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="ignore")


# --- LLM response schemas
class LLMMarketReview(_Out):
    regime: Regime
    risk_multiplier: float = Field(ge=0, le=1)
    commentary: str = Field(max_length=2000)


class LLMSentiment(_Out):
    score: float = Field(ge=-1, le=1)
    confidence: float = Field(ge=0, le=1)
    summary: str = Field(max_length=2000)


class LLMProposal(_Out):
    strategy_name: str
    params: dict[str, float]
    rationale: str = Field(max_length=1000)


class LLMProposals(_Out):
    proposals: list[LLMProposal] = Field(max_length=5)


class LLMCommentary(_Out):
    commentary: str = Field(max_length=3000)


OpsAction = Literal["none", "monitor", "restart_service", "pause_trading", "investigate_manually"]


class LLMIncidentAnalysis(_Out):
    probable_cause: str = Field(max_length=1000)
    suggested_action: OpsAction
    explanation: str = Field(max_length=2000)


# --- agent outputs
class MarketAssessment(_Out):
    symbol: str
    regime: Regime
    volatility_ann: float
    trend_strength: float
    risk_multiplier: float = Field(ge=0, le=1)
    commentary: str = ""
    source: Literal["rules", "rules+llm"] = "rules"
    ts: float


class SentimentReport(_Out):
    symbol: str
    score: float = 0.0
    confidence: float = 0.0
    summary: str = ""
    risk_multiplier: float = Field(1.0, ge=0, le=1)
    source: Literal["llm", "neutral_fallback"] = "neutral_fallback"
    status: Literal["active", "fallback", "off"] = "active"
    ts: float


class StrategyDecision(_Out):
    symbol: str
    strategy_version_id: int
    candle_ts: float
    strategy_weight: float
    regime_multiplier: float
    sentiment_multiplier: float
    final_weight: float
    current_weight: float
    submitted: bool
    reason: str


class EvaluationReport(_Out):
    metrics: dict[str, Any]
    commentary: str = ""


class ResearchReport(_Out):
    considered: int
    created_challengers: list[int]
    rejected: list[dict[str, Any]]
    source: Literal["llm", "fallback_search"]
    notes: str = ""

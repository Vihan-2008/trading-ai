"""Validated outputs of the six desk roles. Model output that fails these is discarded.

Numbers that size or price an order are never taken from these outputs directly: the code clamps
`size_multiplier` to [0, 1] and can only tighten an entry condition, never loosen it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Ref = str  # evidence reference id, e.g. "ind:rsi14", "news:3", "fc:12", "plan:leg0"


class _O(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ScoutOut(_O):
    interpretation: str = Field(max_length=600)
    worth_review: bool
    evidence_refs: list[Ref] = Field(default_factory=list, max_length=12)


class NewsItem(_O):
    id: str = Field(max_length=16)
    title: str = Field(max_length=240)
    url: str = Field(max_length=500)
    source: str = Field(max_length=80)
    published_at: str | None = Field(None, max_length=40)  # ISO 8601 as stated by the source
    claim: str = Field(max_length=400)
    stance: Literal["positive", "negative", "neutral"]
    material: bool


class NewsOut(_O):
    items: list[NewsItem] = Field(default_factory=list, max_length=12)
    conflicting: bool = False
    summary: str = Field("", max_length=800)


class ChartOut(_O):
    timeframe: str = Field(max_length=8)
    bias: Literal["bullish", "bearish", "neutral"]
    evidence_refs: list[Ref] = Field(default_factory=list, max_length=12)
    invalidation: str = Field(max_length=300)
    invalidation_price: float | None = None
    forecast_considered: bool = False
    note: str = Field("", max_length=600)


class StrategistOut(_O):
    action: Literal["act", "skip", "defer"]  # act = enter (trading) / buy-as-planned (investing)
    size_multiplier: float = Field(1.0, ge=0, le=1)
    rationale: str = Field(max_length=800)
    evidence_refs: list[Ref] = Field(default_factory=list, max_length=12)


class Objection(_O):
    claim: str = Field(max_length=300)
    evidence_ref: Ref | None = None
    severity: Literal["low", "medium", "high"]


class SkepticOut(_O):
    objections: list[Objection] = Field(default_factory=list, max_length=8)
    strongest_counter: str = Field(max_length=500)
    invalidation: str = Field(max_length=300)
    material_conflict: bool
    recommend: Literal["proceed", "reduce", "defer", "skip"]


class LeadConditions(_O):
    max_entry_price: float | None = None
    min_entry_price: float | None = None


class LeadOut(_O):
    action: Literal["act", "skip", "defer"]
    size_multiplier: float = Field(1.0, ge=0, le=1)
    rationale: str = Field(max_length=900)
    evidence_refs: list[Ref] = Field(default_factory=list, max_length=16)
    dissent_resolution: str = Field(max_length=600)
    expiry_minutes: int = Field(60, ge=5, le=10080)
    conditions: LeadConditions = LeadConditions()
    confidence: float = Field(ge=0, le=1)


ROLE_SCHEMAS: dict[str, type[_O]] = {
    "scout": ScoutOut,
    "news": NewsOut,
    "chart": ChartOut,
    "strategist": StrategistOut,
    "skeptic": SkepticOut,
    "lead": LeadOut,
}

"""Per-provider daily token and request budgets, enforced before every model call.

Budgets are checked against counts for the current UTC day. The workflow reserve means lower-priority
calls can never use the tokens reserved for SCOUT-to-SKEPTIC.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

WORKFLOW = "workflow"  # SCOUT-to-SKEPTIC review
LOW = "low"  # evaluator commentary, ops explanations, anything else


@dataclass(frozen=True)
class ProviderBudget:
    name: str
    daily_tokens: int
    daily_requests: int
    reserve_fraction: float = 0.6  # share of daily tokens reserved for WORKFLOW
    tokens_per_minute: int = 6000  # pacing, below the provider's observed limit
    requests_per_minute: int = 20

    def __post_init__(self) -> None:
        if self.daily_tokens <= 0 or self.daily_requests <= 0:
            raise ValueError("budgets must be positive")
        if not 0 <= self.reserve_fraction < 1:
            raise ValueError("reserve_fraction must be in [0, 1)")

    @property
    def reserve_tokens(self) -> int:
        return math.floor(self.daily_tokens * self.reserve_fraction)


@dataclass(frozen=True)
class Usage:
    tokens: int = 0
    requests: int = 0


def check(budget: ProviderBudget, used: Usage, est_tokens: int, priority: str) -> tuple[bool, str]:
    """Return (allowed, reason). Refuses before the call, never after."""
    if priority not in (WORKFLOW, LOW):
        return False, f"unknown priority {priority!r}"
    if not isinstance(est_tokens, int) or est_tokens <= 0:
        return False, "estimated tokens must be a positive integer"
    if used.requests + 1 > budget.daily_requests:
        return False, "daily request budget reached"
    if used.tokens + est_tokens > budget.daily_tokens:
        return False, "daily token budget reached"
    if priority == LOW:
        # low priority may only use tokens above the workflow reserve
        if used.tokens + est_tokens > budget.daily_tokens - budget.reserve_tokens:
            return False, "tokens reserved for the trade workflow"
    return True, "ok"


def workflow_reviews_left(budget: ProviderBudget, used: Usage, tokens_per_review: int, requests_per_review: int) -> int:
    """Complete reviews that still fit today. The workflow may use all remaining tokens; the reserve
    only stops lower-priority calls."""
    if tokens_per_review <= 0 or requests_per_review <= 0:
        raise ValueError("per-review usage must be positive")
    by_tokens = (budget.daily_tokens - used.tokens) // tokens_per_review
    by_requests = (budget.daily_requests - used.requests) // requests_per_review
    return max(0, min(by_tokens, by_requests))

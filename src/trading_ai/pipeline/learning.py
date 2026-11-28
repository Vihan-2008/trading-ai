"""Learning thresholds and the evidence checks used for calibration and promotion.

Hard rules (design R2.3 and R2.7):
- 200 scored decisions start CALIBRATION only. They never approve a strategy, prompt, model, or risk change.
- Promotion evidence needs its own sample minimums, per setup and regime, and is shown to the operator only.
- Multiple experiments are corrected with Bonferroni before a p-value is trusted.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

SHADOW_DAYS_TO_START = 30
DECISIONS_TO_START_CALIBRATION = 200
MIN_TRADES_WEIGHT_CHANGE = 30
MIN_TRADES_THRESHOLD_CHANGE = 60
MIN_DECISIONS_CALIBRATION_MAP = 100
MIN_TRADES_PROMOTION = 60
PROMOTION_MARGIN_R = 0.10
ALPHA = 0.05

_NEED = {
    "weight": MIN_TRADES_WEIGHT_CHANGE,
    "threshold": MIN_TRADES_THRESHOLD_CHANGE,
    "calibration": MIN_DECISIONS_CALIBRATION_MAP,
    "promotion": MIN_TRADES_PROMOTION,
}


def calibration_may_start(shadow_days: float, scored_decisions: int) -> bool:
    """Starts calibration only. Says nothing about approving any change."""
    return shadow_days >= SHADOW_DAYS_TO_START and scored_decisions >= DECISIONS_TO_START_CALIBRATION


@dataclass(frozen=True)
class Cell:
    setup: str
    regime: str
    trades: int

    def enough_for(self, change: str) -> bool:
        if change not in _NEED:
            raise ValueError(f"unknown change type {change!r}")
        return self.trades >= _NEED[change]


def bonferroni_threshold(experiments_tried: int, alpha: float = ALPHA) -> float:
    if experiments_tried < 1:
        raise ValueError("experiments_tried must be at least 1")
    return alpha / experiments_tried


def promotion_evidence(
    challenger_expectancy_r: float,
    champion_expectancy_r: float,
    trades: int,
    p_value: float,
    experiments_tried: int,
    beats_no_trade: bool,
    beats_buy_and_hold: bool,
) -> tuple[bool, str]:
    """Advisory only. Returns whether the evidence passes. It never promotes anything: approval is always
    an operator action through the CLI."""
    for name, value in (
        ("challenger expectancy", challenger_expectancy_r),
        ("champion expectancy", champion_expectancy_r),
        ("p-value", p_value),
    ):
        if not math.isfinite(value):
            return False, f"{name} is not finite"
    if trades < MIN_TRADES_PROMOTION:
        return False, f"only {trades} trades; need {MIN_TRADES_PROMOTION}"
    if challenger_expectancy_r - champion_expectancy_r < PROMOTION_MARGIN_R:
        return False, "does not beat the champion by 0.10 R"
    if not (challenger_expectancy_r > 0 and beats_no_trade and beats_buy_and_hold):
        return False, "does not beat no-trade and buy-and-hold after pessimistic costs"
    if p_value > bonferroni_threshold(experiments_tried):
        return False, "not significant after multiple-testing correction"
    return True, "evidence passes; operator approval still required"

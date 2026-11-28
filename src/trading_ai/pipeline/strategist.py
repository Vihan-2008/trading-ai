"""STRATEGIST plan validation: bounded ATR stops, reward-to-risk after costs, horizon limits.

The model may choose among setups that deterministic detection already passed. Numbers come from code, and
anything outside these ranges is rejected rather than clamped silently.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

from trading_ai.pipeline.scout_chart import APPROVED_SETUPS

K_MIN, K_MAX = 1.0, 2.5  # stop distance in ATRs
RR_MIN = 2.0  # reward-to-risk after estimated costs
HORIZON_MIN_H, HORIZON_MAX_H = 1.0, 120.0  # 1 hour to 5 days


@dataclass(frozen=True)
class Proposal:
    setup: str
    entry: float
    atr: float
    stop_atr_multiple: float
    target_r: float  # reward as a multiple of risk, before costs
    horizon_hours: float
    cost_per_unit: float


def validate(p: Proposal) -> tuple[bool, str]:
    vals = (p.entry, p.atr, p.stop_atr_multiple, p.target_r, p.horizon_hours, p.cost_per_unit)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vals):
        return False, "non-finite or non-numeric value"
    if p.entry <= 0 or p.atr <= 0:
        return False, "entry and ATR must be positive"
    if not K_MIN <= p.stop_atr_multiple <= K_MAX:
        return False, f"stop must be {K_MIN}-{K_MAX} ATR"
    if not HORIZON_MIN_H <= p.horizon_hours <= HORIZON_MAX_H:
        return False, "horizon must be 1 hour to 5 days"
    risk = p.stop_atr_multiple * p.atr + p.cost_per_unit
    reward = p.target_r * p.stop_atr_multiple * p.atr - p.cost_per_unit
    if reward / risk < RR_MIN:
        return False, f"reward-to-risk after costs {reward / risk:.2f} below {RR_MIN}"
    return True, "ok"


# --- plan construction for the approved setups -------------------------------------------------------
# PROVISIONAL: these stop multiples, targets and horizons are design starting points. They may run in shadow only.
# They cannot be used for simulated trades until backtesting, the holdout, shadow evaluation and human approval pass.
PROVISIONAL = True
SETUP_RULES: dict[str, tuple[float, float, float]] = {  # name: (stop ATR multiple, target R, horizon hours)
    "trend_pullback": (1.5, 3.5, 48.0),
    "range_mean_reversion": (1.0, 4.0, 24.0),
    "volume_breakout": (2.0, 4.0, 12.0),
}


def simulation_gate() -> tuple[bool, str]:
    """A plan may feed a simulated trade only after the gates in design R5.5 pass. None have run yet."""
    if PROVISIONAL:
        return False, "provisional stop/target rules: not approved for simulated trades"
    return True, "ok"


def propose(entry: float, atr: float, setup_name: str, cost_per_unit: float) -> tuple[Proposal | None, str]:
    """Build a long-only proposal for one approved setup, using a measured round-trip cost.

    Returns (None, reason) when the setup is unknown or the validator refuses the numbers."""
    if setup_name not in SETUP_RULES:
        return None, "setup is not approved"
    stop_k, target_r, horizon = SETUP_RULES[setup_name]
    proposal = Proposal(
        setup=setup_name,
        entry=entry,
        atr=atr,
        stop_atr_multiple=stop_k,
        target_r=target_r,
        horizon_hours=horizon,
        cost_per_unit=cost_per_unit,
    )
    ok, why = validate(proposal)
    return (proposal, "ok") if ok else (None, why)


def choose(detected: list[str], pick: Callable[[list[str]], str] | None = None) -> str | None:
    """Pick one of the setups that deterministic detection already found. A model may only pick, and only from the
    list it was given; any other answer is discarded. With no picker, the fixed approved order decides."""
    candidates = [name for name in APPROVED_SETUPS if name in detected]
    if not candidates:
        return None
    if pick is None:
        return candidates[0]
    answer = pick(list(candidates))
    return answer if answer in candidates else None

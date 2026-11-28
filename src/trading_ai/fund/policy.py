"""Sleeve split and drawdown brake: plain functions, no I/O.

Sleeves per market: investing (`investing:<m>`) and trading (`trading:<m>` plus `lab:<m>`, whose share the
ledger already sizes and caps). The split moves only free cash, a little at a time; nothing is sold to rebalance.
"""

from __future__ import annotations

from dataclasses import dataclass

from trading_ai.fund.config import FundConfigModel

SHRINK_DAYS = 90.0  # half the evidence weight at 90 days of daily returns
MIN_DAYS = 30  # fewer daily returns than this: keep the starting split
# (drawdown at or above, risk multiplier): the book's own 15% halt sits below the last step.
BRAKE_LADDER: tuple[tuple[float, float], ...] = ((0.05, 0.75), (0.08, 0.50), (0.11, 0.25))
RECOVER_MARGIN = 0.015
RECOVER_WAIT_S = 5 * 86400.0


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def shrink(n_days: int) -> float:
    return n_days / (n_days + SHRINK_DAYS) if n_days > 0 else 0.0


def target_weight(prior: float, s_trading: float | None, s_investing: float | None, n_days: int,
                  cfg: FundConfigModel) -> float:
    """The trading sleeve's target share of the market's money."""
    if cfg.mode == "custom" and cfg.custom_trading_weight is not None:
        return clamp(cfg.custom_trading_weight, 0.0, 1.0)
    # The owner's own setup split is never overridden: the bounds widen to include it, so automatic steering
    # only ever tilts away from where the owner started (and never past min_w/max_w beyond that).
    lo, hi = min(cfg.min_w, prior), max(cfg.max_w, prior)
    if n_days < MIN_DAYS or s_trading is None or s_investing is None:
        return prior
    tilt = clamp(cfg.k * shrink(n_days) * (s_trading - s_investing), -cfg.max_tilt, cfg.max_tilt)
    return clamp(prior + tilt, lo, hi)


@dataclass(frozen=True)
class Shift:
    src: str  # "investing" | "trading"
    dst: str
    amount: float
    gap: float  # how far from target, in money (positive)
    capped_by: str  # "gap" | "max_shift" | "free_cash"


def plan_shift(nav: float, trading_equity: float, target: float, free_investing: float, free_trading: float,
               cfg: FundConfigModel) -> Shift | None:
    """One step toward the target split, or None when inside the band or the step would be too small."""
    if nav <= 0:
        return None
    current = trading_equity / nav
    if abs(current - target) <= cfg.drift_band:
        return None
    gap = abs(target - current) * nav
    if current < target:
        src, dst, free = "investing", "trading", free_investing
    else:
        src, dst, free = "trading", "investing", free_trading
    caps = {"gap": gap, "max_shift": cfg.max_shift_pct * nav, "free_cash": max(0.0, free)}
    capped_by = min(caps, key=lambda k: caps[k])
    amount = caps[capped_by]
    if amount < cfg.min_shift_pct * nav:
        return Shift(src, dst, 0.0, gap, capped_by)
    return Shift(src, dst, round(amount, 2), gap, capped_by)


def brake_mult(level: int) -> float:
    return 1.0 if level <= 0 else BRAKE_LADDER[min(level, len(BRAKE_LADDER)) - 1][1]


def level_for(drawdown: float) -> int:
    return sum(1 for th, _ in BRAKE_LADDER if drawdown >= th)


def next_level(drawdown: float, level: int, since_change_s: float) -> int:
    """Deeper at once when the drawdown deepens; back up one step at a time, only after a clear recovery
    (RECOVER_MARGIN under that step's threshold) and RECOVER_WAIT_S since the last change."""
    deep = level_for(drawdown)
    if deep > level:
        return deep
    if level > 0 and since_change_s >= RECOVER_WAIT_S and drawdown <= BRAKE_LADDER[level - 1][0] - RECOVER_MARGIN:
        return level - 1
    return level

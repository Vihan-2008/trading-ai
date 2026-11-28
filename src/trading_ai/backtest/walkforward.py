"""Walk-forward comparison of a candidate strategy against the champion.

Passing these checks makes a candidate *eligible for shadow testing*. It is evidence,
not proof: out-of-sample results can still fail to persist (overfitting, regime change).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from trading_ai.backtest.engine import BacktestParams, align, run_backtest
from trading_ai.risk.limits import RiskLimits
from trading_ai.strategies.base import Candles, Strategy


@dataclass
class Comparison:
    accepted: bool
    reasons: list[str] = field(default_factory=list)
    folds: list[dict[str, Any]] = field(default_factory=list)
    candidate_full: dict[str, Any] = field(default_factory=dict)
    champion_full: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reasons": self.reasons,
            "folds": self.folds,
            "candidate": self.candidate_full,
            "champion": self.champion_full,
        }


def within(value: float, cap: float) -> bool:
    """True only for a finite value at or under the cap. NaN must never pass a risk check."""
    return math.isfinite(value) and value <= cap


def fold_bounds(n: int, warmup: int, folds: int) -> list[tuple[int, int]]:
    usable = n - warmup
    if usable < folds * 10:
        return []
    size = usable // folds
    return [
        (warmup + k * size, warmup + (k + 1) * size if k < folds - 1 else n) for k in range(folds)
    ]


def compare(
    candidate: Strategy,
    champion: Strategy,
    candles: dict[str, Candles],
    limits: RiskLimits,
    bp: BacktestParams,
    *,
    folds: int,
    min_sharpe_improvement: float,
    max_drawdown_tolerance: float,
    min_trades: int,
    start: int | None = None,
) -> Comparison:
    ts, _ = align(candles)
    warmup = max(candidate.warmup_bars, champion.warmup_bars)
    begin = max(warmup, start or 0)
    bounds = fold_bounds(len(ts), begin, folds)
    if not bounds:
        return Comparison(False, ["not enough history for walk-forward test"])

    fold_rows = []
    wins = 0
    for a, b in bounds:
        rc = run_backtest(candidate, candles, limits, bp, a, b).metrics
        rh = run_backtest(champion, candles, limits, bp, a, b).metrics
        better = rc["sharpe"] >= rh["sharpe"] + min_sharpe_improvement
        wins += int(better)
        fold_rows.append(
            {
                "start": a,
                "end": b,
                "candidate_sharpe": rc["sharpe"],
                "champion_sharpe": rh["sharpe"],
                "candidate_return": rc["total_return"],
                "champion_return": rh["total_return"],
                "candidate_better": better,
            }
        )

    full_c = run_backtest(candidate, candles, limits, bp, begin).metrics
    full_h = run_backtest(champion, candles, limits, bp, begin).metrics
    reasons = []
    ok = True
    if wins <= len(bounds) // 2:
        ok = False
        reasons.append(
            f"beat champion by >= {min_sharpe_improvement} Sharpe in only {wins}/{len(bounds)} folds"
        )
    dd_cap = max(full_h["max_drawdown"] * max_drawdown_tolerance, 0.02)
    if not within(full_c["max_drawdown"], dd_cap):
        ok = False
        reasons.append(f"max drawdown {full_c['max_drawdown']:.2%} exceeds allowed {dd_cap:.2%}")
    if full_c["n_trades"] < min_trades:
        ok = False
        reasons.append(f"only {full_c['n_trades']} trades (< {min_trades}); too little evidence")
    if ok:
        reasons.append(f"beat champion in {wins}/{len(bounds)} folds with acceptable drawdown")
    return Comparison(ok, reasons, fold_rows, full_c, full_h)

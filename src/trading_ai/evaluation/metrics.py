"""Performance metrics. These describe the past; they do not predict future returns."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np


def max_drawdown(equity: np.ndarray) -> float:
    if len(equity) == 0:
        return 0.0
    peak = np.maximum.accumulate(equity)
    dd = 1 - equity / np.where(peak > 0, peak, 1)
    return float(np.max(dd))


def compute_metrics(
    equity: np.ndarray,
    bars_per_year: float,
    trade_pnls: Sequence[float] = (),
    fees: float = 0.0,
    n_trades: int = 0,
) -> dict[str, Any]:
    equity = np.asarray(equity, dtype=float)
    if len(equity) < 2 or equity[0] <= 0:
        return {
            "total_return": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "volatility_ann": 0.0,
            "n_trades": n_trades,
            "win_rate": None,
            "profit_factor": None,
            "expectancy": None,
            "fees": fees,
            "final_equity": float(equity[-1]) if len(equity) else 0.0,
            "bars": len(equity),
        }
    r = np.diff(equity) / equity[:-1]
    mu, sd = float(np.mean(r)), float(np.std(r, ddof=1)) if len(r) > 1 else 0.0
    downside = r[r < 0]
    dsd = float(np.sqrt(np.mean(downside**2))) if len(downside) else 0.0
    ann = np.sqrt(bars_per_year)
    wins = [p for p in trade_pnls if p > 0]
    gross_loss = -sum(p for p in trade_pnls if p < 0)
    return {
        "total_return": float(equity[-1] / equity[0] - 1),
        "sharpe": float(mu / sd * ann) if sd > 1e-12 else 0.0,
        "sortino": float(mu / dsd * ann) if dsd > 1e-12 else 0.0,
        "max_drawdown": max_drawdown(equity),
        "volatility_ann": float(sd * ann),
        "n_trades": int(n_trades),
        "win_rate": (len(wins) / len(trade_pnls)) if trade_pnls else None,
        # money made on winning sales / money lost on losing ones, after fees; None without a losing sale
        "profit_factor": (sum(wins) / gross_loss) if gross_loss > 1e-12 else None,
        # average result of one closing sale, after fees, in account money
        "expectancy": float(np.mean(trade_pnls)) if len(trade_pnls) else None,
        "fees": float(fees),
        "final_equity": float(equity[-1]),
        "bars": int(len(equity)),
    }

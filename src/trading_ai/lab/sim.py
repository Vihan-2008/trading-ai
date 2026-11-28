"""Running strategies over a window of aligned daily candles, with the lab's sizing and costs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from trading_ai.backtest.engine import BacktestParams, BacktestResult, run_backtest
from trading_ai.evaluation.metrics import compute_metrics
from trading_ai.lab.stats import finite, simple_returns
from trading_ai.risk.limits import RiskLimits
from trading_ai.strategies.base import Candles, Strategy

START_CASH = 10_000.0
REBALANCE = 0.02
HOLDOUT_FRAC = 0.2


@dataclass(frozen=True)
class Setup:
    market: str
    symbols: tuple[str, ...]
    bars_per_year: float
    cost_bps: float
    limits: RiskLimits = field(repr=False)

    @property
    def sizing(self) -> str:
        n = len(self.symbols)
        return (f"Each of the {n} symbol{'s' if n != 1 else ''} gets an equal slot ({1 / n:.0%} of the money), "
                f"fully used when the rule is in; no borrowing; costs {self.cost_bps:.1f} bps per buy or sell. "
                "The live order-size caps are not applied: this tests the rule, not your account size.")

    def with_cost(self, multiple: float) -> Setup:
        return Setup(self.market, self.symbols, self.bars_per_year, self.cost_bps * multiple, self.limits)


def lab_limits(base: RiskLimits, n_symbols: int) -> RiskLimits:
    """Equal slots, no leverage, no order-size caps. A copy: the loaded limits are never changed."""
    return base.model_copy(update={"max_position_pct": 1.0 / max(1, n_symbols), "max_gross_exposure_pct": 1.0,
                                   "min_order_notional": 0.0, "max_order_notional": 1e15})


def run(strategy: Strategy, candles: dict[str, Candles], setup: Setup, start: int, end: int | None = None) -> BacktestResult:
    bp = BacktestParams(START_CASH, setup.cost_bps, 0.0, REBALANCE, setup.bars_per_year)
    return run_backtest(strategy, candles, setup.limits, bp, start, end)


def holdout_start(n: int, frac: float = HOLDOUT_FRAC) -> int:
    return n - max(1, int(round(n * frac)))


def summary(res: BacktestResult) -> dict[str, Any]:
    m = res.metrics
    return {
        "return": finite(m["total_return"], 4),
        "sharpe": finite(m["sharpe"], 3),
        "max_drawdown": finite(m["max_drawdown"], 4),
        "volatility": finite(m["volatility_ann"], 4),
        "trades": int(m["n_trades"]),
        "win_rate": finite(m["win_rate"], 3) if m["win_rate"] is not None else None,
        "profit_factor": finite(m["profit_factor"], 3) if m.get("profit_factor") is not None else None,
        # per closing sale, as a share of the START_CASH account every run starts with
        "expectancy": finite(m["expectancy"] / START_CASH, 6) if m.get("expectancy") is not None else None,
        "fees": finite(m["fees"], 2),
        "bars": int(m["bars"]),
    }


def curve(res: BacktestResult, points: int = 160) -> list[list[float]]:
    """[[ts, value], ...] thinned for charting, always keeping the last point."""
    n = len(res.equity)
    if n == 0:
        return []
    idx = np.unique(np.linspace(0, n - 1, min(points, n)).astype(int))
    return [[float(res.ts[i]), round(float(res.equity[i]), 2)] for i in idx]


def stitch(parts: list[BacktestResult], bars_per_year: float) -> tuple[BacktestResult, np.ndarray]:
    """Chain separate runs (each starting fresh) into one equity curve by compounding their returns.
    Trades, fees and trade results are summed; fees are scaled to the chained account size."""
    rets = np.concatenate([simple_returns(p.equity) for p in parts]) if parts else np.zeros(0)
    eq = START_CASH * np.concatenate([[1.0], np.cumprod(1.0 + rets)])
    t = np.concatenate([parts[0].ts[:1]] + [p.ts[1:] for p in parts]) if parts else np.zeros(1)
    pnls = [x for p in parts for x in p.trade_pnls]
    trades = sum(p.n_trades for p in parts)
    fees = sum(p.fees for p in parts)
    res = BacktestResult(eq, t[: len(eq)], trades, fees, pnls,
                         compute_metrics(eq, bars_per_year, pnls, fees, trades))
    return res, rets

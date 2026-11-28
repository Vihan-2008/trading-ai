"""Event-driven multi-symbol backtester.

Signals are computed at bar close i and executed at bar open i+1 (no look-ahead).
Position caps mirror the hard risk limits (read-only copy).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from trading_ai.evaluation.metrics import compute_metrics
from trading_ai.risk.limits import RiskLimits, load_limits
from trading_ai.strategies.base import Candles, Strategy


def load_simulation_limits(path: Path) -> RiskLimits:
    """Read-only, frozen copy of the hard limits for *simulation only*.

    The live risk engine process loads its own copy from disk; nothing here can alter it.
    """
    return load_limits(path)[0]


@dataclass(frozen=True)
class BacktestParams:
    starting_cash: float
    fee_bps: float
    slippage_bps: float
    rebalance_threshold: float
    bars_per_year: float


@dataclass
class BacktestResult:
    equity: np.ndarray
    ts: np.ndarray
    n_trades: int
    fees: float
    trade_pnls: list[float] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def align(candles: dict[str, Candles]) -> tuple[np.ndarray, dict[str, Candles]]:
    """Restrict all symbols to their common timestamps."""
    common = None
    for c in candles.values():
        common = set(c.ts.tolist()) if common is None else common & set(c.ts.tolist())
    ts = np.array(sorted(common or []), dtype=float)
    out: dict[str, Candles] = {}
    for sym, c in candles.items():
        mask = np.isin(c.ts, ts)
        out[sym] = Candles(
            c.ts[mask], c.open[mask], c.high[mask], c.low[mask], c.close[mask], c.volume[mask]
        )
    return ts, out


def run_backtest(
    strategy: Strategy,
    candles: dict[str, Candles],
    limits: RiskLimits,
    bp: BacktestParams,
    start: int = 0,
    end: int | None = None,
) -> BacktestResult:
    ts, data = align(candles)
    n = len(ts)
    end = n if end is None else min(end, n)
    symbols = sorted(data)
    if n < 2 or end - start < 2:
        eq = np.array([bp.starting_cash, bp.starting_cash])
        return BacktestResult(eq, ts[:2], 0, 0.0, [], compute_metrics(eq, bp.bars_per_year))

    # weights use full history up to `end` so indicators are warmed up before `start`
    weights = {s: strategy.target_weights(data[s].slice(end), bp.bars_per_year) for s in symbols}

    cash = bp.starting_cash
    qty = dict.fromkeys(symbols, 0.0)
    cost_basis = dict.fromkeys(symbols, 0.0)
    fee_rate, slip = bp.fee_bps / 1e4, bp.slippage_bps / 1e4
    fees_total, n_trades = 0.0, 0
    trade_pnls: list[float] = []
    equity = [bp.starting_cash]
    eq_ts = [ts[start]]

    for i in range(start, end - 1):
        nxt = i + 1
        # targets from bar i, capped like the risk engine would
        tgt = {s: min(float(weights[s][i]), limits.max_position_pct) for s in symbols}
        gross = sum(tgt.values())
        if gross > limits.max_gross_exposure_pct:
            scale = limits.max_gross_exposure_pct / gross
            tgt = {s: w * scale for s, w in tgt.items()}

        px_open = {s: float(data[s].open[nxt]) for s in symbols}
        eq_open = cash + sum(qty[s] * px_open[s] for s in symbols)
        # sells first to free cash
        for s in sorted(symbols, key=lambda s: tgt[s] - qty[s] * px_open[s] / eq_open):
            cur_w = qty[s] * px_open[s] / eq_open if eq_open > 0 else 0.0
            dw = tgt[s] - cur_w
            if abs(dw) < bp.rebalance_threshold and not (tgt[s] == 0 and qty[s] > 0):
                continue
            notional = abs(dw) * eq_open
            if notional < limits.min_order_notional and not (tgt[s] == 0 and qty[s] > 0):
                continue
            if dw > 0:
                price = px_open[s] * (1 + slip)
                notional = min(notional, limits.max_order_notional, cash / (1 + fee_rate))
                if notional <= 0:
                    continue
                q = notional / price
                fee = notional * fee_rate
                cash -= notional + fee
                qty[s] += q
                cost_basis[s] += notional + fee
            else:
                price = px_open[s] * (1 - slip)
                q = qty[s] if tgt[s] == 0 else min(qty[s], notional / price)
                if q <= 0:
                    continue
                proceeds = q * price
                fee = proceeds * fee_rate
                basis = cost_basis[s] * (q / qty[s])
                trade_pnls.append(proceeds - fee - basis)
                cash += proceeds - fee
                cost_basis[s] -= basis
                qty[s] -= q
                if qty[s] <= 1e-12:
                    qty[s], cost_basis[s] = 0.0, 0.0
            fees_total += fee
            n_trades += 1
        equity.append(cash + sum(qty[s] * float(data[s].close[nxt]) for s in symbols))
        eq_ts.append(ts[nxt])

    eq = np.array(equity)
    metrics = compute_metrics(eq, bp.bars_per_year, trade_pnls, fees_total, n_trades)
    return BacktestResult(eq, np.array(eq_ts), n_trades, fees_total, trade_pnls, metrics)

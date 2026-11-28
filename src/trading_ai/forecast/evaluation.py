"""Pure-numpy helpers for the Kronos walk-forward evaluation (no torch).

Leakage rules: an origin `i` is the index of the last CLOSED candle the model sees. The context is
bars [i - C + 1, i]; the target for horizon h is close[i + h]. The paper strategy enters at
open[i + 1]. Nothing at index > i is used to make a decision at origin i.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class Series:
    ts: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray


def parse_bulk_csv(text: str) -> Series:
    """Kraken bulk OHLCVT CSV: ts,open,high,low,close,volume,trades (ts = candle open, UTC)."""
    a = np.loadtxt(io.StringIO(text), delimiter=",", ndmin=2)
    return Series(a[:, 0], a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5])


def parse_kraken_ohlc(rows: list[list[Any]]) -> Series:
    """Kraken REST OHLC rows: [time, open, high, low, close, vwap, volume, count]."""
    a = np.array([[float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6])]
                  for r in rows])
    return Series(a[:, 0], a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5])


def origin_indices(n: int, context: int, max_h: int, stride: int, start: int | None = None) -> np.ndarray:
    """Origins i with a full context behind them and every target (i + max_h) inside the data."""
    first = context - 1 if start is None else max(start, context - 1)
    last = n - 1 - max_h
    if last < first:
        return np.zeros(0, dtype=int)
    return np.arange(first, last + 1, stride, dtype=int)


# ------------------------------------------------------------------ statistics
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (math.nan, math.nan)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (c - h, c + h)


def block_bootstrap_skill(
    err_model: np.ndarray, err_base: np.ndarray, block: int, n_boot: int = 2000, seed: int = 0
) -> tuple[float, float]:
    """95% CI of skill = 1 - MAE_model / MAE_base by a paired moving-block bootstrap.

    Errors are paired by origin; blocks of `block` consecutive origins are resampled together to
    respect the autocorrelation of overlapping targets.
    """
    em, eb = np.abs(err_model), np.abs(err_base)
    n = len(em)
    if n == 0:
        return (math.nan, math.nan)
    b = max(1, min(block, n))
    rng = np.random.default_rng(seed)
    nblocks = math.ceil(n / b)
    starts = rng.integers(0, n - b + 1, size=(n_boot, nblocks))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]).reshape(n_boot, -1)[:, :n]
    skills = 1 - em[idx].mean(axis=1) / eb[idx].mean(axis=1)
    lo, hi = np.percentile(skills, [2.5, 97.5])
    return (float(lo), float(hi))


def forecast_metrics(
    pred_lr: np.ndarray,
    real_lr: np.ndarray,
    p10: np.ndarray,
    p90: np.ndarray,
    real_close: np.ndarray,
    block: int,
    min_move: float,
    seed: int = 0,
) -> dict[str, Any]:
    """Metrics for one (asset, interval, horizon). Inputs are aligned per origin.

    pred_lr: log(mean Kronos close at h / last close); real_lr: log(close[i+h] / close[i]).
    Baseline is the last price (predicted log return 0).
    """
    n = len(real_lr)
    err_k = pred_lr - real_lr
    err_b = -real_lr
    mae_k = float(np.mean(np.abs(err_k))) if n else math.nan
    mae_b = float(np.mean(np.abs(err_b))) if n else math.nan
    skill = 1 - mae_k / mae_b if n and mae_b > 0 else math.nan
    lo, hi = block_bootstrap_skill(err_k, err_b, block, seed=seed)
    nz = real_lr != 0
    hits_all = int(np.sum(np.sign(pred_lr[nz]) == np.sign(real_lr[nz])))
    big = np.abs(real_lr) >= min_move
    hits_big = int(np.sum(np.sign(pred_lr[big]) == np.sign(real_lr[big])))
    cover = (real_close >= p10) & (real_close <= p90)
    return {
        "n": int(n),
        "mae_kronos": mae_k,
        "rmse_kronos": float(np.sqrt(np.mean(err_k**2))) if n else math.nan,
        "mae_baseline": mae_b,
        "rmse_baseline": float(np.sqrt(np.mean(err_b**2))) if n else math.nan,
        "skill": skill,
        "skill_ci95": [lo, hi],
        "bootstrap_block": int(block),
        "hit_rate": hits_all / int(nz.sum()) if nz.sum() else math.nan,
        "hit_n": int(nz.sum()),
        "hit_ci95": list(wilson(hits_all, int(nz.sum()))),
        "hit_rate_excl_small": hits_big / int(big.sum()) if big.sum() else math.nan,
        "hit_n_excl_small": int(big.sum()),
        "hit_ci95_excl_small": list(wilson(hits_big, int(big.sum()))),
        "min_move_logret": float(min_move),
        "band_coverage_p10_p90": float(np.mean(cover)) if n else math.nan,
        "mean_pred_logret": float(np.mean(pred_lr)) if n else math.nan,
        "mean_real_logret": float(np.mean(real_lr)) if n else math.nan,
    }


# ------------------------------------------------------------------ paper strategy
@dataclass(frozen=True)
class Costs:
    fee_per_side: float = 0.0080  # 80 bps taker
    slip_per_side: float = 0.0002  # 2 bps

    @property
    def round_trip(self) -> float:
        return 2 * (self.fee_per_side + self.slip_per_side)


def simulate_long(
    s: Series, origin: int, atr_value: float, costs: Costs, max_hold: int = 48,
    stop_atr: float = 2.0, reward_risk: float = 2.0,
) -> dict[str, Any] | None:
    """Enter long at open[origin + 1]; stop entry - 2*ATR; target entry + 2*(entry - stop).

    If a bar touches both stop and target, the stop is assumed first (conservative). A bar that
    opens through the stop or target exits at its open. Unfinished trades (data ends) return None.
    """
    e = origin + 1
    last = e + max_hold - 1
    if last >= len(s.close):
        return None
    entry = float(s.open[e])
    stop = entry - stop_atr * atr_value
    target = entry + reward_risk * (entry - stop)
    exit_px, exit_i, why = float(s.close[last]), last, "time"
    for j in range(e, last + 1):
        o, h, lo = float(s.open[j]), float(s.high[j]), float(s.low[j])
        if j > e and o <= stop:
            exit_px, exit_i, why = o, j, "stop_gap"
            break
        if j > e and o >= target:
            exit_px, exit_i, why = o, j, "target_gap"
            break
        if lo <= stop:
            exit_px, exit_i, why = stop, j, "stop"
            break
        if h >= target:
            exit_px, exit_i, why = target, j, "target"
            break
    buy = entry * (1 + costs.slip_per_side) * (1 + costs.fee_per_side)
    sell = exit_px * (1 - costs.slip_per_side) * (1 - costs.fee_per_side)
    return {
        "origin": int(origin), "entry_ts": float(s.ts[e]), "exit_index": int(exit_i),
        "entry": entry, "exit": exit_px, "reason": why,
        "gross_ret": exit_px / entry - 1, "net_ret": sell / buy - 1,
    }


def run_book(
    s: Series, candidates: list[tuple[int, float]], costs: Costs, max_hold: int = 48
) -> list[dict[str, Any]]:
    """One position at a time per asset: a setup is skipped while a trade is open."""
    trades: list[dict[str, Any]] = []
    busy_until = -1
    for origin, atr_value in sorted(candidates):
        if origin <= busy_until:
            continue
        t = simulate_long(s, origin, atr_value, costs, max_hold)
        if t is None:
            continue
        trades.append(t)
        busy_until = t["exit_index"]
    return trades


def trade_stats(trades: list[dict[str, Any]], min_trades: int = 30) -> dict[str, Any]:
    r = np.array([t["net_ret"] for t in trades], dtype=float)
    n = len(r)
    if n == 0:
        return {"trades": 0, "win_rate": math.nan, "mean_net": math.nan, "total_net": 0.0,
                "compounded": 0.0, "max_drawdown": 0.0, "enough_data": False,
                "note": "no trades"}
    eq = np.cumprod(1 + r)
    peak = np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:]
    dd = float(np.max(1 - eq / peak))
    wins = int(np.sum(r > 0))
    return {
        "trades": n,
        "win_rate": wins / n,
        "win_rate_ci95": list(wilson(wins, n)),
        "mean_net": float(r.mean()),
        "mean_net_se": float(r.std(ddof=1) / math.sqrt(n)) if n > 1 else math.nan,
        "total_net": float(r.sum()),
        "compounded": float(eq[-1] - 1),
        "max_drawdown": dd,
        "enough_data": n >= min_trades,
        "note": "" if n >= min_trades else f"fewer than {min_trades} trades: too few to conclude",
    }

"""Monte Carlo portfolio risk: what a set of holdings could do over the next few weeks.

Paths are drawn with a stationary block bootstrap of the holdings' own daily returns (Politis and Romano):
whole runs of real days are resampled together, so the fat tails, volatility clusters and the way the
holdings move together all come from history rather than from a bell curve. The model is then checked
against history: a one-day value-at-risk estimated from past data only should be broken on about 5% of
the following days (Kupiec test). Breaking it far more often means the model understates risk.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from trading_ai.lab.data import LabError
from trading_ai.lab.stats import finite, norm_ppf

MAX_PATHS = 20_000
MAX_HORIZON = 252
MIN_RETURNS = 60
FAN_POINTS = 60


def block_indices(rng: np.random.Generator, n_obs: int, paths: int, horizon: int, mean_block: float) -> np.ndarray:
    """paths x horizon indices into n_obs returns; each step starts a new block with probability 1/mean_block,
    otherwise continues the current one (wrapping round to the start)."""
    p_new = 1.0 / max(1.0, mean_block)
    starts = rng.integers(0, n_obs, size=(paths, horizon))
    new = rng.random((paths, horizon)) < p_new
    idx = np.empty((paths, horizon), dtype=np.int64)
    idx[:, 0] = starts[:, 0]
    for h in range(1, horizon):
        idx[:, h] = np.where(new[:, h], starts[:, h], (idx[:, h - 1] + 1) % n_obs)
    return idx


def kupiec(breaches: int, n: int, p: float) -> float | None:
    """p-value of the proportion-of-failures test: is the breach rate consistent with p?"""
    if n <= 0:
        return None
    x = breaches
    phat = x / n
    ll0 = (n - x) * math.log(1 - p) + x * math.log(p)
    ll1 = ((n - x) * math.log(1 - phat) if x < n else 0.0) + (x * math.log(phat) if x > 0 else 0.0)
    lr = max(0.0, -2.0 * (ll0 - ll1))
    return math.erfc(math.sqrt(lr / 2.0))  # chi-squared with one degree of freedom


def var_backtest(port_r: np.ndarray, window: int, level: float = 0.95) -> dict[str, Any] | None:
    """Rolling one-day historical VaR from the previous `window` days only, checked against the next day."""
    n = len(port_r) - window
    if n < 30:
        return None
    q = 1 - level
    breaches = 0
    for t in range(window, len(port_r)):
        var = -np.quantile(port_r[t - window:t], q)
        if -port_r[t] > var:
            breaches += 1
    rate = breaches / n
    pv = kupiec(breaches, n, q)
    if pv is not None and pv < 0.05:
        read = ("understates risk: losses beyond the estimate came more often than they should"
                if rate > q else "overstates risk: losses beyond the estimate came less often than expected")
    else:
        read = "consistent with history: losses beyond the estimate came about as often as they should"
    return {"days_tested": n, "window": window, "expected_rate": q, "breach_rate": finite(rate, 4),
            "breaches": breaches, "p_value": finite(pv, 4), "reading": read}


def simulate(closes: dict[str, np.ndarray], ts: np.ndarray, weights: dict[str, float], *, horizon: int = 21,
             paths: int = 5000, mean_block: float = 5.0, seed: int = 7, bars_per_year: float = 252.0,
             lookback: int | None = None) -> dict[str, Any]:
    """closes: aligned daily closes per symbol. weights: share of the account in each symbol, negative for one
    held short (the rest is cash, which earns nothing here; it includes what short sales brought in). Returns the
    distribution of the account's value `horizon` days ahead."""
    if not 1 <= horizon <= MAX_HORIZON:
        raise LabError(f"horizon must be 1 to {MAX_HORIZON} days")
    if not 100 <= paths <= MAX_PATHS:
        raise LabError(f"paths must be 100 to {MAX_PATHS}")
    syms = [s for s in weights if abs(weights[s]) > 1e-12]
    if not syms:
        raise LabError("nothing is held, so there is no market risk to simulate")
    w = np.array([weights[s] for s in syms], dtype=float)
    if np.abs(w).sum() > 1.0 + 1e-9:
        raise LabError("the holdings, long and short together, add up to more than the whole account")
    px = np.column_stack([np.asarray(closes[s], dtype=float) for s in syms])
    if lookback:
        px, ts = px[-(lookback + 1):], ts[-(lookback + 1):]
    rets = px[1:] / px[:-1] - 1.0
    rets = np.nan_to_num(rets, nan=0.0, posinf=0.0, neginf=0.0)
    n_obs = len(rets)
    if n_obs < MIN_RETURNS:
        raise LabError(f"only {n_obs} daily returns in common; need {MIN_RETURNS}")
    rng = np.random.default_rng(seed)
    idx = block_indices(rng, n_obs, paths, horizon, mean_block)
    cash = 1.0 - float(w.sum())
    value = np.full((paths, horizon), cash)
    finals = np.empty((paths, len(syms)))
    for j in range(len(syms)):
        g = np.cumprod(1.0 + rets[idx, j], axis=1)
        value += w[j] * g
        finals[:, j] = w[j] * (g[:, -1] - 1.0)
    end = value[:, -1] - 1.0
    peak = np.maximum.accumulate(np.concatenate([np.ones((paths, 1)), value], axis=1), axis=1)
    dd = np.max(1.0 - np.concatenate([np.ones((paths, 1)), value], axis=1) / peak, axis=1)

    def var_cvar(level: float) -> tuple[float, float]:
        cut = np.quantile(end, 1 - level)
        tail = end[end <= cut]
        return float(-cut), float(-tail.mean()) if len(tail) else float(-cut)

    v95, c95 = var_cvar(0.95)
    v99, c99 = var_cvar(0.99)
    # who causes the bad outcomes: average contribution of each holding in the worst 5% of paths
    worst = end <= np.quantile(end, 0.05)
    tail_contrib = finals[worst].mean(axis=0) if worst.any() else np.zeros(len(syms))
    tail_total = float(tail_contrib.sum())
    holdings = [{"symbol": s, "weight": finite(float(w[j]), 4),
                 "tail_loss": finite(float(-tail_contrib[j]), 4),
                 "tail_share": finite(float(tail_contrib[j] / tail_total), 3) if abs(tail_total) > 1e-12 else None,
                 "vol_ann": finite(float(np.std(rets[:, j], ddof=1) * math.sqrt(bars_per_year)), 4)}
                for j, s in ((int(j), syms[int(j)]) for j in np.argsort(tail_contrib))]  # biggest tail loss first

    # the same holdings over real history: worst actual stretch, and how a normal curve would have judged it
    port_r = rets @ w
    mu, sd = float(port_r.mean()), float(port_r.std(ddof=1))
    worst_hist = None
    if n_obs >= horizon:
        growth = np.cumprod(1.0 + rets, axis=0)
        growth = np.vstack([np.ones((1, len(syms))), growth])
        window_ret = ((growth[horizon:] / growth[:-horizon]) - 1.0) @ w
        k = int(np.argmin(window_ret))
        worst_hist = {"return": finite(float(window_ret[k]), 4), "from": float(ts[k]), "to": float(ts[k + horizon])}
    normal_var95 = -(mu * horizon - norm_ppf(0.95) * sd * math.sqrt(horizon))
    steps = np.unique(np.linspace(0, horizon - 1, min(FAN_POINTS, horizon)).astype(int))
    fan = {f"p{q}": [finite(float(np.quantile(value[:, h], q / 100) - 1.0), 4) for h in steps]
           for q in (5, 25, 50, 75, 95)}
    with np.errstate(invalid="ignore", divide="ignore"):  # a holding whose price never moved has no correlation
        corr = np.corrcoef(rets.T) if len(syms) > 1 else np.ones((1, 1))
    avg_corr = float((corr.sum() - len(syms)) / (len(syms) * (len(syms) - 1))) if len(syms) > 1 else None
    pct = {f"p{q}": finite(float(np.quantile(end, q / 100)), 4) for q in (1, 5, 25, 50, 75, 95, 99)}
    return {
        "tool": "montecarlo", "horizon_days": horizon, "paths": paths, "mean_block_days": mean_block,
        "history_days": n_obs, "history": {"from": float(ts[0]), "to": float(ts[-1])},
        "invested": finite(float(np.abs(w).sum()), 4), "cash": finite(cash, 4),
        "short": finite(float(-w[w < 0].sum()), 4),
        "end_return": pct, "prob_loss": finite(float(np.mean(end < 0)), 4),
        "prob_loss_10": finite(float(np.mean(end < -0.10)), 4),
        "var95": finite(v95, 4), "cvar95": finite(c95, 4), "var99": finite(v99, 4), "cvar99": finite(c99, 4),
        "normal_var95": finite(normal_var95, 4),
        "drawdown": {f"p{q}": finite(float(np.quantile(dd, q / 100)), 4) for q in (50, 95, 99)},
        "fan": {"day": [int(h) + 1 for h in steps], **fan},
        "holdings": holdings, "avg_correlation": finite(avg_corr, 3),
        "worst_history": worst_hist,
        "model_check": var_backtest(port_r, min(250, max(60, n_obs // 2))),
        "caveats": [
            f"Built from {n_obs} days of history; a crash bigger than any in that window cannot appear.",
            "Holdings are kept as they are for the whole horizon: no stops, trading or new cash.",
            f"Value at risk 95% means a loss this large or larger came up in 5% of the {paths} simulated paths.",
        ],
    }

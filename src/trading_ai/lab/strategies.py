"""Strategies the lab can test, and the settings grids it tunes over.

The moving-average crossover lives here and is deliberately NOT added to the strategy registry in
strategies/base.py: the older engine's researcher picks from that registry at random, so registering it
would change what the live paper engine tries.
"""

from __future__ import annotations

import itertools
from typing import Any

import numpy as np

from trading_ai.lab.data import LabError
from trading_ai.strategies.base import Candles, ParamSpec, Strategy
from trading_ai.strategies.indicators import ema
from trading_ai.strategies.mean_reversion import MeanReversion
from trading_ai.strategies.trend import TrendFollowing

MAX_SETTINGS = 80
# Settings that only scale how much of the slot is used. The lab always fills the slot, so a rule is
# compared with holding on equal terms, and these are never tuned or swept.
SIZING_PARAMS = ("weight", "max_weight")


def sma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if n < 1 or len(x) < n:
        return out
    c = np.cumsum(np.insert(np.asarray(x, dtype=float), 0, 0.0))
    out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


class MACrossover(Strategy):
    name = "ma_crossover"
    description = "Moving-average crossover: hold while the fast average is above the slow one, otherwise stay out."
    param_specs = (
        ParamSpec("fast", "int", 2, 100, 20, "fast average length (days)"),
        ParamSpec("slow", "int", 5, 300, 50, "slow average length (days)"),
        ParamSpec("use_ema", "int", 0, 1, 0, "0 = simple averages, 1 = exponential averages"),
        ParamSpec("weight", "float", 0.05, 1.0, 1.0, "share of the symbol's slot held when in"),
    )

    @classmethod
    def check_constraints(cls, p: dict[str, Any]) -> None:
        if p["fast"] >= p["slow"]:
            raise ValueError("fast must be shorter than slow")

    @property
    def warmup_bars(self) -> int:
        return int(self.params["slow"])

    def _weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        p = self.params
        avg = ema if p["use_ema"] else sma
        fast, slow = avg(c.close, int(p["fast"])), avg(c.close, int(p["slow"]))
        with np.errstate(invalid="ignore"):
            on = np.nan_to_num(fast, nan=0.0) > np.nan_to_num(slow, nan=np.inf)
        return np.where(on, p["weight"], 0.0)


class Hold(Strategy):
    """The baseline every result is compared with: hold every symbol in equal parts."""

    name = "hold"
    description = "Hold every symbol in equal parts."
    param_specs = ()

    @property
    def warmup_bars(self) -> int:
        return 0

    def _weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        return np.ones(len(c))


LAB_STRATEGIES: dict[str, type[Strategy]] = {
    MACrossover.name: MACrossover,
    TrendFollowing.name: TrendFollowing,
    MeanReversion.name: MeanReversion,
}

DEFAULT_GRIDS: dict[str, dict[str, list[float]]] = {
    "ma_crossover": {"fast": [5, 10, 20, 30, 50], "slow": [30, 50, 100, 150, 200], "use_ema": [0, 1]},
    "trend_following": {"fast_ema": [8, 12, 20], "slow_ema": [30, 48, 100], "vol_lookback": [20, 60]},
    "mean_reversion": {"rsi_period": [7, 14], "entry_rsi": [25, 30, 35], "exit_rsi": [50, 60],
                       "trend_ema": [50, 100, 200]},
}


def strategy_class(name: str) -> type[Strategy]:
    cls = LAB_STRATEGIES.get(name)
    if cls is None:
        raise LabError(f"unknown strategy {name!r}; choose from {', '.join(sorted(LAB_STRATEGIES))}")
    return cls


def pinned(cls: type[Strategy], params: dict[str, Any] | None = None) -> dict[str, Any]:
    """The settings with every sizing setting at 1 (the full slot)."""
    names = {p.name for p in cls.param_specs}
    return dict(params or {}, **{k: 1.0 for k in SIZING_PARAMS if k in names})


def build(name: str, params: dict[str, Any] | None = None) -> Strategy:
    cls = strategy_class(name)
    try:
        return cls(pinned(cls, params))
    except ValueError as e:
        raise LabError(str(e)) from None


def grid_settings(cls: type[Strategy], grid: dict[str, list[float]] | None = None,
                  base: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every valid combination of the grid, other settings at `base` (or the defaults). Capped."""
    g = grid if grid is not None else DEFAULT_GRIDS.get(cls.name, {})
    known = {p.name for p in cls.param_specs}
    bad = set(g) - known
    if bad:
        raise LabError(f"{cls.name} has no setting called {', '.join(sorted(bad))}")
    sizing = set(g) & set(SIZING_PARAMS)
    if sizing:
        raise LabError(f"{', '.join(sorted(sizing))} only sets position size, which the lab keeps fixed")
    try:
        start = dict(cls.validate_params(pinned(cls, base)))
    except ValueError as e:
        raise LabError(str(e)) from None
    keys = sorted(g)
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for values in itertools.product(*(g[k] for k in keys)):
        cand = dict(start, **dict(zip(keys, values, strict=True)))
        try:
            valid = cls.validate_params(cand)
        except ValueError:
            continue
        key = tuple(sorted(valid.items()))
        if key not in seen:
            seen.add(key)
            out.append(valid)
    if not out:
        raise LabError("no valid combination of settings in that grid")
    if len(out) > MAX_SETTINGS:
        raise LabError(f"{len(out)} combinations is too many to test fairly; at most {MAX_SETTINGS}")
    return out


def describe() -> list[dict[str, Any]]:
    return [{"name": n, "description": c.description,
             "params": [{"name": p.name, "kind": p.kind, "low": p.low, "high": p.high, "default": p.default,
                         "description": p.description} for p in c.param_specs if p.name not in SIZING_PARAMS],
             "grid": DEFAULT_GRIDS.get(n, {})}
            for n, c in LAB_STRATEGIES.items()]

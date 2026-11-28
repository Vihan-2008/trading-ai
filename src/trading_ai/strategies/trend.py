from __future__ import annotations

from typing import Any

import numpy as np

from trading_ai.strategies.base import Candles, ParamSpec, Strategy, register
from trading_ai.strategies.indicators import ema, realized_vol


@register
class TrendFollowing(Strategy):
    name = "trend_following"
    description = (
        "Long when fast EMA > slow EMA and price > slow EMA; size by volatility targeting, "
        "flat otherwise."
    )
    param_specs = (
        ParamSpec("fast_ema", "int", 5, 60, 12, "fast EMA span (bars)"),
        ParamSpec("slow_ema", "int", 20, 300, 48, "slow EMA span (bars)"),
        ParamSpec("vol_lookback", "int", 20, 500, 96, "realized volatility window (bars)"),
        ParamSpec("target_ann_vol", "float", 0.1, 1.5, 0.5, "annualized vol target per position"),
        ParamSpec("max_weight", "float", 0.05, 1.0, 0.25, "max weight per symbol"),
    )

    @classmethod
    def check_constraints(cls, p: dict[str, Any]) -> None:
        if p["fast_ema"] >= p["slow_ema"]:
            raise ValueError("fast_ema must be < slow_ema")

    @property
    def warmup_bars(self) -> int:
        return int(max(self.params["slow_ema"], self.params["vol_lookback"]))

    def _weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        p = self.params
        fast = ema(c.close, p["fast_ema"])
        slow = ema(c.close, p["slow_ema"])
        vol = realized_vol(c.close, p["vol_lookback"], bars_per_year)
        on = (fast > slow) & (c.close > slow)
        with np.errstate(divide="ignore", invalid="ignore"):
            size = np.where(vol > 0, p["target_ann_vol"] / vol, 0.0)
        return np.where(on, np.minimum(size, p["max_weight"]), 0.0)

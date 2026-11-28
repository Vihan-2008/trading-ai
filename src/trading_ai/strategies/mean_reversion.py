from __future__ import annotations

from typing import Any

import numpy as np

from trading_ai.strategies.base import Candles, ParamSpec, Strategy, register
from trading_ai.strategies.indicators import ema, rsi


@register
class MeanReversion(Strategy):
    name = "mean_reversion"
    description = (
        "Buy oversold dips (RSI below entry) while price is above a long trend EMA; "
        "exit when RSI recovers above exit level or trend breaks."
    )
    param_specs = (
        ParamSpec("rsi_period", "int", 5, 50, 14, "RSI period (bars)"),
        ParamSpec("entry_rsi", "float", 10, 40, 30, "enter long below this RSI"),
        ParamSpec("exit_rsi", "float", 45, 80, 55, "exit above this RSI"),
        ParamSpec("trend_ema", "int", 50, 500, 200, "trend filter EMA span"),
        ParamSpec("weight", "float", 0.05, 1.0, 0.2, "position weight when long"),
    )

    @classmethod
    def check_constraints(cls, p: dict[str, Any]) -> None:
        if p["entry_rsi"] >= p["exit_rsi"]:
            raise ValueError("entry_rsi must be < exit_rsi")

    @property
    def warmup_bars(self) -> int:
        return int(max(self.params["trend_ema"], self.params["rsi_period"] + 1))

    def _weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        p = self.params
        r = rsi(c.close, p["rsi_period"])
        trend = ema(c.close, p["trend_ema"])
        w = np.zeros(len(c))
        in_pos = False
        for i in range(len(c)):
            if np.isnan(r[i]):
                continue
            uptrend = c.close[i] > trend[i]
            if not in_pos and r[i] < p["entry_rsi"] and uptrend:
                in_pos = True
            elif in_pos and (r[i] > p["exit_rsi"] or c.close[i] < trend[i] * 0.97):
                in_pos = False
            w[i] = p["weight"] if in_pos else 0.0
        return w

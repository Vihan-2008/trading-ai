"""SCOUT (unusual activity) and CHART (setup detection) on closed candles. Deterministic; no model calls.

Inputs are closed 5-minute candles. Non-finite or malformed data produces a reject with a reason, never a guess.
Setups are the three approved ones only: trend pullback, range mean reversion, and volume breakout. Where paper
short selling is allowed, each has a mirror image for falling prices (a bounce in a downtrend, a stretch to the
upper band, a break below the range on volume), checked only when no long setup matched.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from trading_ai.strategies.base import Candles
from trading_ai.strategies.indicators import ema, rsi

VOLUME_SPIKE = 2.0  # last bar volume at least 2x its 20-bar average
RANGE_EXPANSION = 2.0  # last bar range at least 2x its 20-bar average range
MIN_BARS = 60
APPROVED_SETUPS = ("trend_pullback", "range_mean_reversion", "volume_breakout")


@dataclass(frozen=True)
class Signal:
    symbol: str
    kind: str  # "unusual_volume", "range_expansion"
    detail: str


@dataclass(frozen=True)
class Setup:
    symbol: str
    name: str
    reference_price: float
    atr: float
    detail: str
    direction: str = "long"  # long = buy first; short = sell first and buy back lower


def _clean(c: Candles) -> tuple[bool, str]:
    arrays = (c.open, c.high, c.low, c.close, c.volume)
    if any(len(a) != len(c.close) for a in arrays):
        return False, "misaligned candle arrays"
    if len(c.close) < MIN_BARS:
        return False, f"need {MIN_BARS} bars"
    for a in arrays:
        if not np.all(np.isfinite(a)):
            return False, "non-finite candle values"
    if np.any(c.close <= 0) or np.any(c.high < c.low):
        return False, "invalid prices"
    return True, "ok"


def atr(c: Candles, period: int = 14) -> float:
    prev_close = np.concatenate(([c.close[0]], c.close[:-1]))
    tr = np.maximum.reduce([c.high - c.low, np.abs(c.high - prev_close), np.abs(c.low - prev_close)])
    return float(np.mean(tr[-period:]))


def scout(symbol: str, c: Candles) -> list[Signal] | str:
    ok, why = _clean(c)
    if not ok:
        return why
    avg_vol = float(np.mean(c.volume[-21:-1]))
    last_vol = float(c.volume[-1])
    rng = c.high - c.low
    avg_rng = float(np.mean(rng[-21:-1]))
    signals: list[Signal] = []
    if avg_vol > 0 and last_vol / avg_vol >= VOLUME_SPIKE:
        signals.append(Signal(symbol, "unusual_volume", f"volume {last_vol / avg_vol:.1f}x its 20-bar average"))
    if avg_rng > 0 and float(rng[-1]) / avg_rng >= RANGE_EXPANSION:
        signals.append(Signal(symbol, "range_expansion", f"range {float(rng[-1]) / avg_rng:.1f}x its 20-bar average"))
    return signals


def chart(symbol: str, c: Candles, allow_short: bool = False) -> Setup | str:
    """Return the first approved setup that matches the latest bar, or a reason for no setup. With
    `allow_short`, the mirrored short setups are checked when no long one matched."""
    ok, why = _clean(c)
    if not ok:
        return why
    close = c.close
    px = float(close[-1])
    a = atr(c)
    if not (a > 0 and math.isfinite(a)):
        return "ATR not usable"
    ema20 = float(ema(close, 20)[-1])
    ema50 = float(ema(close, 50)[-1])
    r = float(rsi(close, 14)[-1])
    if not math.isfinite(r):
        return "RSI not available"

    # 1. trend pullback: uptrend, price pulled back to near the 20-EMA, RSI cooling but not oversold
    if ema20 > ema50 and abs(px - ema20) <= 1.5 * a and 40 <= r <= 55:
        return Setup(symbol, "trend_pullback", px, a, f"EMA20 {ema20:.4f} above EMA50 {ema50:.4f}; RSI {r:.1f}")

    # 2. range mean reversion: close near the lower band of a 20-bar band, RSI low
    window = close[-20:]
    mid, sd = float(np.mean(window)), float(np.std(window, ddof=1))
    lower = mid - 2 * sd
    if sd > 0 and px <= lower and r < 35:
        return Setup(symbol, "range_mean_reversion", px, a, f"at lower band {lower:.4f}; RSI {r:.1f}")

    # 3. volume breakout: close above the prior 20-bar high on a volume spike (catalyst checked elsewhere)
    prior_high = float(np.max(c.high[-21:-1]))
    avg_vol = float(np.mean(c.volume[-21:-1]))
    if px > prior_high and avg_vol > 0 and float(c.volume[-1]) / avg_vol >= 2.0:
        return Setup(symbol, "volume_breakout", px, a, f"close above prior 20-bar high {prior_high:.4f} on volume")
    if not allow_short:
        return "no approved setup on the latest bar"

    # mirrored for falling prices (short: sell first, buy back lower)
    if ema20 < ema50 and abs(px - ema20) <= 1.5 * a and 45 <= r <= 60:
        return Setup(symbol, "trend_pullback", px, a, f"EMA20 {ema20:.4f} below EMA50 {ema50:.4f}; RSI {r:.1f}",
                     "short")
    upper = mid + 2 * sd
    if sd > 0 and px >= upper and r > 65:
        return Setup(symbol, "range_mean_reversion", px, a, f"at upper band {upper:.4f}; RSI {r:.1f}", "short")
    prior_low = float(np.min(c.low[-21:-1]))
    if px < prior_low and avg_vol > 0 and float(c.volume[-1]) / avg_vol >= 2.0:
        return Setup(symbol, "volume_breakout", px, a, f"close below prior 20-bar low {prior_low:.4f} on volume",
                     "short")
    return "no approved setup on the latest bar (long or short)"

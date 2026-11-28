"""Validation of closed OHLCV candles before they are given to a forecaster.

Conventions: timestamps are UTC epoch seconds of the candle OPEN (Kraken). Prices are in the quote
currency, volume in base units, and `amount` (quote turnover) is approximated as close * volume.
Malformed data is rejected with a reason string; it is never repaired by guessing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Validated:
    ts: np.ndarray  # candle open times, strictly increasing, spacing exactly interval_min * 60
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    interval_min: int
    cutoff_ts: float  # close time of the last observed candle = last_ts + interval * 60
    gaps_dropped: int  # number of bars discarded before the last contiguous segment

    @property
    def amount(self) -> np.ndarray:
        return self.close * self.volume

    def __len__(self) -> int:
        return len(self.ts)

    def tail(self, n: int) -> Validated:
        """The last `n` bars (cutoff unchanged)."""
        if n >= len(self.ts):
            return self
        return Validated(
            self.ts[-n:], self.open[-n:], self.high[-n:], self.low[-n:], self.close[-n:],
            self.volume[-n:], self.interval_min, self.cutoff_ts, self.gaps_dropped,
        )


def _arr(x: Sequence[float] | np.ndarray) -> np.ndarray:
    return np.asarray(x, dtype=float).reshape(-1)


def validate_closed(
    ts: Sequence[float] | np.ndarray,
    open: Sequence[float] | np.ndarray,  # noqa: A002 - mirrors the OHLC column name
    high: Sequence[float] | np.ndarray,
    low: Sequence[float] | np.ndarray,
    close: Sequence[float] | np.ndarray,
    volume: Sequence[float] | np.ndarray,
    interval_min: int,
    now: float,
    min_bars: int,
) -> Validated | str:
    """Return the last contiguous run of closed, well-formed candles, or a reason string."""
    if interval_min <= 0:
        return f"invalid interval_min {interval_min}"
    t, o, h, lo, c, v = (_arr(a) for a in (ts, open, high, low, close, volume))
    n = len(t)
    if any(len(a) != n for a in (o, h, lo, c, v)):
        return "misaligned candle arrays"
    if n == 0:
        return f"no candles (need {min_bars})"
    step = interval_min * 60.0

    if not all(np.all(np.isfinite(a)) for a in (t, o, h, lo, c, v)):
        return "non-finite candle values"
    if n > 1:
        d = np.diff(t)
        if np.any(d < 0):
            return "timestamps are not sorted ascending"
        dup = d == 0
        if np.any(dup):
            for i in np.nonzero(dup)[0]:
                a = np.array([o[i], h[i], lo[i], c[i], v[i]])
                b = np.array([o[i + 1], h[i + 1], lo[i + 1], c[i + 1], v[i + 1]])
                if not np.array_equal(a, b):
                    return f"conflicting duplicate candles at ts={t[i]:.0f}"
            keep = np.concatenate(([True], ~dup))
            t, o, h, lo, c, v = (a[keep] for a in (t, o, h, lo, c, v))
    if np.any(o <= 0) or np.any(h <= 0) or np.any(lo <= 0) or np.any(c <= 0):
        return "non-positive prices"
    if np.any(h < np.maximum(o, c)):
        return "high below max(open, close)"
    if np.any(lo > np.minimum(o, c)):
        return "low above min(open, close)"
    if np.any(v < 0):
        return "negative volume"

    # Drop a trailing candle that has not closed yet (only the last one may be open).
    if len(t) and t[-1] + step > now:
        t, o, h, lo, c, v = (a[:-1] for a in (t, o, h, lo, c, v))
    if len(t) and t[-1] + step > now:
        return "more than one candle is not closed yet (clock skew?)"
    if len(t) == 0:
        return f"no closed candles (need {min_bars})"

    # Keep only the last contiguous segment.
    start = 0
    if len(t) > 1:
        breaks = np.nonzero(np.diff(t) != step)[0]
        if len(breaks):
            start = int(breaks[-1]) + 1
    gaps_dropped = start
    t, o, h, lo, c, v = (a[start:] for a in (t, o, h, lo, c, v))
    if len(t) < min_bars:
        return (
            f"last contiguous segment has {len(t)} closed bars, need {min_bars}"
            + (f" ({gaps_dropped} bars before a gap dropped)" if gaps_dropped else "")
        )
    return Validated(
        ts=t, open=o, high=h, low=lo, close=c, volume=v, interval_min=int(interval_min),
        cutoff_ts=float(t[-1] + step), gaps_dropped=gaps_dropped,
    )

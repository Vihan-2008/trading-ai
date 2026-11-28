"""Fund metrics from book snapshots: flow-adjusted daily returns, Sharpe, volatility, period returns.

A transfer or contribution is not a gain: each day's return is (change in equity - change in money put in)
divided by the previous day's equity.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

DAY = 86400.0
SHARPE_MIN_DAYS = 60
ANNUAL_DAYS = {"crypto": 365, "us": 252, "in": 252}


def daily_points(rows: Iterable[tuple[float, float, float]]) -> dict[int, tuple[float, float]]:
    """rows: (ts, equity, net_contributed) for one book -> {utc day: (equity, contributed)} at the day's last
    snapshot."""
    out: dict[int, tuple[float, float, float]] = {}
    for ts, eq, c in rows:
        d = int(ts // DAY)
        if d not in out or ts >= out[d][0]:
            out[d] = (ts, eq, c)
    return {d: (v[1], v[2]) for d, v in out.items()}


def combine(books: list[dict[int, tuple[float, float]]]) -> list[tuple[int, float, float]]:
    """Sum several books day by day. Before a book's first day it counts as zero; after, a missing day repeats
    its last value."""
    days = sorted({d for b in books for d in b})
    last: list[tuple[float, float]] = [(0.0, 0.0)] * len(books)
    out = []
    for d in days:
        for i, b in enumerate(books):
            if d in b:
                last[i] = b[d]
        out.append((d, sum(x[0] for x in last), sum(x[1] for x in last)))
    return out


def returns(series: list[tuple[int, float, float]]) -> list[float]:
    r = []
    for (_, e0, c0), (_, e1, c1) in zip(series, series[1:], strict=False):
        if e0 > 0:
            r.append((e1 - e0 - (c1 - c0)) / e0)
    return r


def sharpe(r: list[float], periods: int, min_days: int = SHARPE_MIN_DAYS) -> float | None:
    if len(r) < max(2, min_days):
        return None
    m = sum(r) / len(r)
    var = sum((x - m) ** 2 for x in r) / (len(r) - 1)
    if var <= 0:
        return None
    return m / math.sqrt(var) * math.sqrt(periods)


def vol_annual(r: list[float], periods: int) -> float | None:
    if len(r) < 2:
        return None
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / (len(r) - 1)) * math.sqrt(periods)


def period_return(r: list[float], days: int) -> float | None:
    """Compounded return over the last `days` daily returns (None if there are fewer)."""
    if len(r) < days:
        return None
    g = 1.0
    for x in r[-days:]:
        g *= 1 + x
    return g - 1

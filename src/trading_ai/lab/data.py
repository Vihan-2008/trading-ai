"""Loading stored daily candles for the lab, and the per-market conventions it uses."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import numpy as np
from sqlalchemy import func, select

from trading_ai.core.models import Candle
from trading_ai.markets.catalog import market_of
from trading_ai.markets.fees import FeeSchedules
from trading_ai.strategies.base import Candles

DAY = 86400.0
DAILY = 1440
BARS_PER_YEAR = {"crypto": 365.0, "us": 252.0, "in": 248.0}
MIN_HISTORY = 120  # fewer daily bars than this cannot be split into tuning and test periods
MARKET_PROXY = {"us": "US:SPY", "crypto": "BTC/USD"}
_RAW = re.compile(r"^[A-Z0-9:/._&-]{1,40}$")


class LabError(ValueError):
    """A request the lab cannot answer; the message is shown to the user as is."""


def canonical(raw: str, market: str | None = None) -> str:
    """Accept 'US:SPY', 'SPY' (with market us), 'US-SPY', 'BTC/USD', 'BTC-USD', 'BTC' (crypto), 'NSE:TCS'.
    Spellings without ':' or '/' exist so the command line works through deploy/remote.ps1."""
    s = raw.strip().upper()
    if not _RAW.match(s):
        raise LabError(f"not a symbol: {raw[:40]!r}")
    if s.startswith(("US:", "NSE:")) or "/" in s:
        return s
    for prefix, canon in (("US-", "US:"), ("US_", "US:"), ("NSE-", "NSE:"), ("NSE_", "NSE:")):
        if s.startswith(prefix):
            return canon + s[len(prefix):]
    if market == "us":
        return "US:" + s
    if market == "in":
        return "NSE:" + s
    if "-" in s:
        base, quote = s.split("-", 1)
        return f"{base}/{quote}"
    if market == "crypto":
        return s + "/USD"
    raise LabError(f"say which market {raw!r} trades in (crypto, us or in)")


def one_market(symbols: Iterable[str]) -> str:
    markets = {market_of(s) for s in symbols}
    if len(markets) != 1:
        raise LabError("pick symbols from one market: their trading days and currencies differ")
    return markets.pop()


async def load_daily(s: Any, symbols: Iterable[str]) -> dict[str, Candles]:
    out: dict[str, Candles] = {}
    for sym in symbols:
        rows = (await s.execute(select(Candle).where(Candle.symbol == sym, Candle.interval_min == DAILY)
                                .order_by(Candle.ts))).scalars().all()
        if rows:
            out[sym] = Candles.from_rows(list(rows))
    return out


async def symbols_with_history(s: Any, min_bars: int = MIN_HISTORY) -> dict[str, list[list[Any]]]:
    """market -> [[symbol, bars], ...] for every symbol with enough daily bars, longest history first."""
    rows = (await s.execute(select(Candle.symbol, func.count()).where(Candle.interval_min == DAILY)
                            .group_by(Candle.symbol).having(func.count() >= min_bars))).all()
    out: dict[str, list[list[Any]]] = {"crypto": [], "us": [], "in": []}
    for sym, n in rows:
        out[market_of(sym)].append([sym, int(n)])
    for v in out.values():
        v.sort(key=lambda x: (-x[1], x[0]))
    return out


def align_days(candles: dict[str, Candles]) -> tuple[np.ndarray, dict[str, Candles]]:
    """Keep the calendar days (UTC) every symbol traded. Stock bars are stamped at the session open and
    crypto bars at midnight, so exact timestamps would not line up; the day does."""
    common: set[int] | None = None
    keyed: dict[str, dict[int, int]] = {}
    for sym, c in candles.items():
        idx = {int(t // DAY): i for i, t in enumerate(c.ts)}  # the last bar of a day wins
        keyed[sym] = idx
        common = set(idx) if common is None else common & set(idx)
    days = np.array(sorted(common or []), dtype=np.int64)
    out: dict[str, Candles] = {}
    for sym, c in candles.items():
        pick = np.array([keyed[sym][int(d)] for d in days], dtype=np.int64)
        out[sym] = Candles(days.astype(float) * DAY, c.open[pick], c.high[pick], c.low[pick],
                           c.close[pick], c.volume[pick])
    return days.astype(float) * DAY, out


def cost_bps(market: str, sched: FeeSchedules) -> float:
    """Approximate cost of one buy or one sell, in basis points of the amount traded."""
    if market == "crypto":
        return float(sched.crypto.taker_bps + sched.crypto.extra_slippage_bps)
    if market == "us":
        u = sched.us
        return float(u.slippage_bps + u.assumed_half_spread_bps + u.sec_fee_per_million_sell / 1e2 / 2)
    f = sched.in_
    per_side = (f.stt_pct + f.stamp_duty_buy_pct / 2 + f.exchange_txn_pct + f.sebi_fee_pct
                + f.gst_pct * (f.exchange_txn_pct + f.sebi_fee_pct + f.brokerage_pct)) * 1e4
    return float(per_side + f.slippage_bps)


def require(candles: dict[str, Candles], symbols: list[str], min_bars: int = MIN_HISTORY) -> None:
    missing = [s for s in symbols if s not in candles]
    if missing:
        raise LabError(f"no daily prices stored for {', '.join(missing)}")
    short = [f"{s} ({len(candles[s])})" for s in symbols if len(candles[s]) < min_bars]
    if short:
        raise LabError(f"need at least {min_bars} daily bars; too short: {', '.join(short)}")

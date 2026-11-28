"""Static facts about each market: currency, sessions, how prices are observed and fills simulated.

Symbols: crypto keeps Kraken-style "BTC/USD"; US stocks are "US:AAPL"; NSE stocks are "NSE:INFY".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

MarketId = Literal["crypto", "us", "in"]
MARKETS: tuple[MarketId, ...] = ("crypto", "us", "in")
MODES = ("investing", "trading")


@dataclass(frozen=True)
class Market:
    id: MarketId
    label: str
    currency: str
    tz: str
    open_t: time | None  # None = 24/7
    close_t: time | None
    # How a paper fill is priced:
    #   book           - walk the public order book snapshot (Kraken)
    #   quote          - IEX top-of-book, else IEX last trade + assumed half spread
    #   official_close - official closing price of the first session after the order (NSE
    #                    post-close session). Only EOD data exists for this market.
    fill_model: Literal["book", "quote", "official_close"]
    fractional: bool
    intraday_feed: bool


CATALOG: dict[str, Market] = {
    "crypto": Market("crypto", "Crypto", "USD", "UTC", None, None, "book", True, True),
    "us": Market("us", "US stocks", "USD", "America/New_York", time(9, 30), time(16, 0), "quote",
                 True, True),
    "in": Market("in", "Indian stocks (NSE)", "INR", "Asia/Kolkata", time(9, 15), time(15, 30),
                 "official_close", False, False),
}


def market_of(symbol: str) -> MarketId:
    if symbol.startswith("US:"):
        return "us"
    if symbol.startswith("NSE:"):
        return "in"
    return "crypto"


def book_id(mode: str, market: str) -> str:
    return f"{mode}:{market}"


LIVE_PREFIX = "live:"


def is_live_book_id(bid: str) -> bool:
    """Real-money books live only in the separate executor's private journal (docs/LIVE_TRADING_DESIGN.md).
    The paper ledger and every request writer refuse their ids, so paper cash can never reach one."""
    return str(bid).strip().lower().startswith(LIVE_PREFIX)


def split_book(bid: str) -> tuple[str, str]:
    if is_live_book_id(bid):
        raise ValueError(f"{bid} is a real-money book id; the paper ledger does not handle it")
    mode, market = bid.split(":", 1)
    return mode, market


def session_open(market: str, ts: float) -> bool:
    """Regular session on a weekday. Exchange holidays are not modelled: on a holiday no new
    prices arrive, so price-freshness checks defer orders exactly as they do on a weekend."""
    m = CATALOG[market]
    if m.open_t is None or m.close_t is None:
        return True
    local = datetime.fromtimestamp(ts, ZoneInfo(m.tz))
    if local.weekday() >= 5:
        return False
    return m.open_t <= local.time() < m.close_t


def session_date(market: str, ts: float) -> str:
    """The exchange-local calendar date of a timestamp (YYYY-MM-DD)."""
    return datetime.fromtimestamp(ts, ZoneInfo(CATALOG[market].tz)).date().isoformat()


def next_session_open(market: str, ts: float) -> float:
    """`ts` itself if the session is open, else the next weekday open (holidays not modelled)."""
    m = CATALOG[market]
    if m.open_t is None or session_open(market, ts):
        return ts
    tz = ZoneInfo(m.tz)
    day = datetime.fromtimestamp(ts, tz).date()
    for add in range(0, 8):
        d = day + timedelta(days=add)
        if d.weekday() >= 5:
            continue
        start = datetime.combine(d, m.open_t, tz).timestamp()
        if start > ts:
            return start
    return ts + 86400


def first_close_session(market: str, ts: float) -> str:
    """Earliest session whose official close an order created at `ts` may trade at: the same day if
    created before that day's close on a weekday, otherwise the next weekday (holidays: no data)."""
    m = CATALOG[market]
    tz = ZoneInfo(m.tz)
    local = datetime.fromtimestamp(ts, tz)
    d = local.date()
    if m.close_t is not None and (local.weekday() >= 5 or local.time() >= m.close_t):
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def _next_weekday(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


# The NSE bhavcopy (official closing prices) is published in the evening after the session; noon
# the next day leaves room for a late file.
OFFICIAL_CLOSE_GRACE = time(12, 0)


def fill_window_end(market: str, ts: float) -> float | None:
    """Earliest expiry that still gives an order created at `ts` a real chance to fill: two
    sessions, so one exchange holiday or a missing data file does not kill it.

    crypto trades 24/7 (None: no minimum). US stocks fill only during a session with a fresh quote,
    so an order created on Friday evening must live until Monday's close. NSE orders fill at the
    official close of the first session after the order, published in the evening; a Monday
    11:00 purchase therefore needs to outlive Monday 19:00, and a Friday-night one Monday's close."""
    m = CATALOG[market]
    if m.close_t is None or m.open_t is None:
        return None
    tz = ZoneInfo(m.tz)
    if m.fill_model == "official_close":
        second = _next_weekday(date.fromisoformat(first_close_session(market, ts)))
        return datetime.combine(second + timedelta(days=1), OFFICIAL_CLOSE_GRACE, tz).timestamp()
    local = datetime.fromtimestamp(ts, tz)
    first = local.date()
    if first.weekday() >= 5 or local.time() >= m.close_t:
        first = _next_weekday(first)
    return datetime.combine(_next_weekday(first), m.close_t, tz).timestamp()

"""Read-only Tiingo client for US stock market data (IEX top-of-book, IEX intraday bars, EOD prices).

GET only. Only `ALLOWED_HOST` and paths under `ALLOWED_PATH_PREFIXES` can be requested; anything else
raises before a connection is made. Redirects are never followed.

The API key is sent ONLY in the `Authorization: Token <key>` header. It never appears in a URL, a log
line, an exception message or incident text: every message this module produces passes through
`redact()`, and transport exceptions are re-raised `from None` so the original request (which carries
the header) is not chained onto the error.

Free tier (Tiingo pricing page, not verified live here): 50 requests/hour, 1,000/day, 500 unique
symbols/month. `TiingoBudget` keeps an in-process count below that (45/hour, 950/day by default) and
raises `TiingoBudgetExhausted` instead of calling once it is spent. Retries count against the budget.

Field names come from Tiingo's documentation and test fixtures, not from a live response. Parsing is
defensive: a missing or malformed field skips that value (or that row); nothing is invented.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import SecretStr

ALLOWED_HOST = "api.tiingo.com"
ALLOWED_PATH_PREFIXES = ("/iex/", "/tiingo/daily/")
BASE_URL = f"https://{ALLOWED_HOST}"
_TICKER_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,15}$")
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class TiingoError(RuntimeError):
    pass


class TiingoBudgetExhausted(TiingoError):
    pass


class TiingoBudget:
    """In-process request budget: a rolling one-hour window plus a per-UTC-day count."""

    def __init__(self, per_hour: int = 45, per_day: int = 950, clock: Callable[[], float] = time.time):
        self.per_hour = per_hour
        self.per_day = per_day
        self._clock = clock
        self._hour: deque[float] = deque()
        self._day = ""
        self._day_count = 0

    def _roll(self, now: float) -> None:
        while self._hour and now - self._hour[0] >= 3600:
            self._hour.popleft()
        day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self._day_count = day, 0

    def remaining(self) -> tuple[int, int]:
        """(requests left this rolling hour, requests left this UTC day)."""
        self._roll(self._clock())
        return self.per_hour - len(self._hour), self.per_day - self._day_count

    def spend(self) -> None:
        now = self._clock()
        self._roll(now)
        if self._day_count >= self.per_day:
            raise TiingoBudgetExhausted("tiingo request budget exhausted (daily)")
        if len(self._hour) >= self.per_hour:
            raise TiingoBudgetExhausted("tiingo request budget exhausted (hourly)")
        self._hour.append(now)
        self._day_count += 1


class FileTiingoBudget(TiingoBudget):
    """The same limits, counted in a small SQLite file shared by every process and surviving restarts,
    so a crash-restart loop cannot spend the free tier's hourly/daily quota again and again."""

    def __init__(self, path: str, per_hour: int = 45, per_day: int = 950,
                 clock: Callable[[], float] = time.time) -> None:
        super().__init__(per_hour, per_day, clock)
        import sqlite3
        from pathlib import Path

        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS calls (ts REAL NOT NULL)")

    def _counts(self, now: float) -> tuple[int, int]:
        day_start = datetime.fromtimestamp(now, UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        hour = self._db.execute("SELECT COUNT(*) FROM calls WHERE ts > ?", (now - 3600,)).fetchone()[0]
        day = self._db.execute("SELECT COUNT(*) FROM calls WHERE ts >= ?", (day_start,)).fetchone()[0]
        return int(hour), int(day)

    def remaining(self) -> tuple[int, int]:
        h, d = self._counts(self._clock())
        return self.per_hour - h, self.per_day - d

    def spend(self) -> None:
        now = self._clock()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute("DELETE FROM calls WHERE ts < ?", (now - 2 * 86400,))
            h, d = self._counts(now)
            if d >= self.per_day:
                raise TiingoBudgetExhausted("tiingo request budget exhausted (daily)")
            if h >= self.per_hour:
                raise TiingoBudgetExhausted("tiingo request budget exhausted (hourly)")
            self._db.execute("INSERT INTO calls (ts) VALUES (?)", (now,))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise


def parse_ts(value: Any) -> float | None:
    """ISO-8601 timestamp with an explicit offset -> epoch seconds. Naive or malformed -> None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


def parse_date(value: Any) -> str | None:
    """Tiingo EOD `date` ("2026-11-12T00:00:00.000Z") -> "2026-11-12"."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    day = value[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    return day


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def to_ticker(symbol: str) -> str:
    """"US:BRK.B" -> "brk-b" (Tiingo uses '-' for share classes). Raises on anything not ticker-shaped."""
    raw = symbol[3:] if symbol.startswith("US:") else symbol
    t = raw.strip().lower().replace(".", "-")
    if not _TICKER_RE.fullmatch(t):
        raise TiingoError(f"not a valid ticker: {raw[:20]!r}")
    return t


@dataclass(frozen=True)
class IexQuote:
    ticker: str
    bid: float | None
    ask: float | None
    last: float | None
    quote_ts: float | None  # when the bid/ask was valid at IEX
    last_ts: float | None  # when the last sale happened
    volume: float | None


@dataclass(frozen=True)
class Bar:
    ts: float  # the bar's `date` field as epoch seconds (see stocks_service for the convention)
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class EodBar:
    date: str  # session date YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: float
    adj_open: float
    adj_high: float
    adj_low: float
    adj_close: float
    adj_volume: float
    div_cash: float  # 0 when absent
    split_factor: float  # 1 when absent


@dataclass(frozen=True)
class TickerMeta:
    ticker: str
    name: str | None
    exchange: str | None


def parse_iex(data: Any) -> list[IexQuote]:
    out: list[IexQuote] = []
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("ticker"), str):
            continue
        last = _num(item.get("tngoLast"))
        if last is None or last <= 0:
            last = _num(item.get("last"))
        generic_ts = parse_ts(item.get("timestamp"))
        out.append(
            IexQuote(
                ticker=item["ticker"].lower(),
                bid=_num(item.get("bidPrice")),
                ask=_num(item.get("askPrice")),
                last=last,
                quote_ts=parse_ts(item.get("quoteTimestamp")) or generic_ts,
                last_ts=parse_ts(item.get("lastSaleTimestamp")) or generic_ts,
                volume=_num(item.get("volume")),
            )
        )
    return out


def parse_bars(data: Any) -> list[Bar]:
    out: list[Bar] = []
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, dict):
            continue
        ts = parse_ts(item.get("date"))
        o, h, lo, c = (_num(item.get(k)) for k in ("open", "high", "low", "close"))
        if ts is None or o is None or h is None or lo is None or c is None:
            continue
        if min(o, h, lo, c) <= 0 or h < max(o, c, lo) or lo > min(o, c):
            continue
        vol = _num(item.get("volume"))
        out.append(Bar(ts, o, h, lo, c, vol if vol is not None and vol >= 0 else 0.0))
    return out


def parse_eod(data: Any) -> list[EodBar]:
    out: list[EodBar] = []
    if not isinstance(data, list):
        return out
    keys = ("open", "high", "low", "close", "volume", "adjOpen", "adjHigh", "adjLow", "adjClose", "adjVolume")
    for item in data:
        if not isinstance(item, dict):
            continue
        day = parse_date(item.get("date"))
        vals = [_num(item.get(k)) for k in keys]
        if day is None or any(v is None for v in vals):
            continue
        o, h, lo, c, v, ao, ah, al, ac, av = (float(x) for x in vals)  # type: ignore[arg-type]
        if min(o, h, lo, c, ao, ah, al, ac) <= 0 or v < 0 or av < 0:
            continue
        div = _num(item.get("divCash"))
        split = _num(item.get("splitFactor"))
        out.append(
            EodBar(
                date=day, open=o, high=h, low=lo, close=c, volume=v,
                adj_open=ao, adj_high=ah, adj_low=al, adj_close=ac, adj_volume=av,
                div_cash=div if div is not None and div > 0 else 0.0,
                split_factor=split if split is not None and split > 0 else 1.0,
            )
        )
    out.sort(key=lambda b: b.date)
    return out


def parse_meta(data: Any) -> TickerMeta | None:
    if not isinstance(data, dict) or not isinstance(data.get("ticker"), str):
        return None
    name = data.get("name")
    exch = data.get("exchangeCode")
    return TickerMeta(
        ticker=data["ticker"].lower(),
        name=name.strip()[:160] if isinstance(name, str) and name.strip() else None,
        exchange=exch.strip()[:16] if isinstance(exch, str) and exch.strip() else None,
    )


class TiingoClient:
    def __init__(
        self,
        api_key: SecretStr | str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        budget: TiingoBudget | None = None,
        max_attempts: int = 3,
        backoff_s: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        if not key or not key.strip():
            raise TiingoError("tiingo api key is empty")
        self._key = key.strip()
        self.budget = budget or TiingoBudget()
        self._max_attempts = max(1, max_attempts)
        self._backoff_s = backoff_s
        self._sleep = sleep
        # The key is NOT a default header of the client (so it never shows in the client's repr);
        # it is attached per request in _get.
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={"User-Agent": "trading-ai-paper/0.1", "Accept": "application/json"},
        )

    def __repr__(self) -> str:
        return "TiingoClient(<redacted>)"

    def redact(self, text: str) -> str:
        return text.replace(self._key, "***") if self._key else text

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def check_url(url: httpx.URL) -> None:
        if url.scheme != "https" or url.host != ALLOWED_HOST:
            raise TiingoError(f"refusing request to host {url.host!r}")
        path = url.path
        if ".." in path or not any(path.startswith(p) for p in ALLOWED_PATH_PREFIXES):
            raise TiingoError(f"refusing request to path {path!r}")
        if any(k.lower() in ("token", "apikey", "api_key") for k in url.params.keys()):
            raise TiingoError("credentials must not be sent in the URL")

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        url = httpx.URL(BASE_URL + path, params=params or {})
        self.check_url(url)
        last_err = "no attempt made"
        for attempt in range(self._max_attempts):
            self.budget.spend()  # raises TiingoBudgetExhausted before any call
            try:
                resp = await self._client.get(url, headers={"Authorization": f"Token {self._key}"})
            except httpx.TimeoutException:
                last_err = "timeout"
            except httpx.HTTPError as e:
                last_err = type(e).__name__
            else:
                if resp.status_code == 200:
                    try:
                        return resp.json()
                    except ValueError:
                        raise TiingoError(f"tiingo {url.path}: response is not JSON") from None
                if resp.status_code not in _RETRY_STATUS:
                    raise TiingoError(self.redact(f"tiingo {url.path}: HTTP {resp.status_code}")) from None
                last_err = f"HTTP {resp.status_code}"
            if attempt + 1 < self._max_attempts:
                await self._sleep(self._backoff_s * 2**attempt)
        raise TiingoError(self.redact(f"tiingo {url.path}: failed after {self._max_attempts} attempts ({last_err})"))

    async def iex_quotes(self, tickers: list[str]) -> list[IexQuote]:
        if not tickers:
            return []
        clean = [to_ticker(t) for t in tickers]
        return parse_iex(await self._get("/iex/", {"tickers": ",".join(clean)}))

    async def iex_bars(self, ticker: str, start_date: str, resample: str = "1hour") -> list[Bar]:
        t = to_ticker(ticker)
        return parse_bars(
            await self._get(f"/iex/{t}/prices", {"startDate": start_date, "resampleFreq": resample})
        )

    async def eod_prices(self, ticker: str, start_date: str) -> list[EodBar]:
        t = to_ticker(ticker)
        return parse_eod(await self._get(f"/tiingo/daily/{t}/prices", {"startDate": start_date}))

    async def metadata(self, ticker: str) -> TickerMeta | None:
        t = to_ticker(ticker)
        return parse_meta(await self._get(f"/tiingo/daily/{t}"))

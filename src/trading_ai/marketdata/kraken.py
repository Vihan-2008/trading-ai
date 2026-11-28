"""Read-only client for Kraken's PUBLIC market-data REST API.

There is deliberately no authentication, no request signing, and no access to
private/trading endpoints. Only the endpoints in ALLOWED_ENDPOINTS can be called.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

import httpx

from trading_ai.marketdata.request_budget import (
    PIPELINE_POLICY,
    SCAN,
    BudgetPolicy,
    acquire,
    open_budget,
)

BASE_URL = "https://api.kraken.com/0/public"
ALLOWED_ENDPOINTS = frozenset({"OHLC", "Ticker", "Depth", "Time", "AssetPairs"})
log = logging.getLogger(__name__)
TICKER_BATCH = 20  # pairs per Ticker request


class MarketDataError(RuntimeError):
    pass


@dataclass(frozen=True)
class CandleRow:
    ts: float
    open: float
    high: float
    low: float
    close: float
    volume: float

    def is_valid(self) -> bool:
        vals = (self.open, self.high, self.low, self.close)
        return (
            all(v > 0 for v in vals)
            and self.high >= max(self.open, self.close, self.low)
            and self.low <= min(self.open, self.close)
            and self.volume >= 0
        )


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    last: float


def _result_payload(data: dict[str, Any]) -> Any:
    errors = data.get("error") or []
    if errors:
        raise MarketDataError("kraken error: " + "; ".join(map(str, errors)))
    result = data.get("result")
    if not isinstance(result, dict) or not result:
        raise MarketDataError("kraken: empty result")
    return result


def _first_pair_value(result: dict[str, Any]) -> Any:
    for k, v in result.items():
        if k != "last":
            return v
    raise MarketDataError("kraken: no pair in result")


def parse_ohlc(data: dict[str, Any], drop_last: bool = True) -> list[CandleRow]:
    rows = _first_pair_value(_result_payload(data))
    out = [
        CandleRow(
            ts=float(r[0]),
            open=float(r[1]),
            high=float(r[2]),
            low=float(r[3]),
            close=float(r[4]),
            volume=float(r[6]),
        )
        for r in rows
    ]
    # Kraken's final row is the still-forming candle; only closed candles are stored.
    return out[:-1] if drop_last and out else out


def parse_ticker(data: dict[str, Any]) -> Quote:
    t = _first_pair_value(_result_payload(data))
    return Quote(bid=float(t["b"][0]), ask=float(t["a"][0]), last=float(t["c"][0]))


@dataclass(frozen=True)
class TickerStats:
    bid: float
    ask: float
    last: float
    volume_24h: float  # base-asset volume over the last 24 hours

    @property
    def quote_volume_24h(self) -> float:
        return self.volume_24h * self.last


def parse_ticker_stats(data: dict[str, Any]) -> dict[str, TickerStats]:
    """Parse a (possibly multi-pair) Ticker response keyed by Kraken's result key."""
    out: dict[str, TickerStats] = {}
    for key, t in _result_payload(data).items():
        try:
            out[key] = TickerStats(
                bid=float(t["b"][0]),
                ask=float(t["a"][0]),
                last=float(t["c"][0]),
                volume_24h=float(t["v"][1]),
            )
        except (KeyError, IndexError, TypeError, ValueError):
            continue  # malformed entry: treated as "no data" by the scanner
    return out


def parse_depth(data: dict[str, Any]) -> tuple[list[list[float]], list[list[float]]]:
    d = _first_pair_value(_result_payload(data))
    bids = [[float(p), float(q)] for p, q, *_ in d["bids"]]
    asks = [[float(p), float(q)] for p, q, *_ in d["asks"]]
    bids.sort(key=lambda x: -x[0])
    asks.sort(key=lambda x: x[0])
    return bids, asks


class KrakenPublicClient:
    """`budget_path` (optional) puts every call behind a request budget (marketdata/request_budget.py).
    `priority` is "core" for BTC/ETH feeds and "scan" for universe scanning. `policy.fail_open` decides what happens
    when the budget file fails: the live feed proceeds (it must never stall), the pipeline's call fails."""

    # Attempts before giving up. Scans wait (they never take the reserve), so a cold start can still build the universe.
    CORE_ATTEMPTS = 4
    SCAN_ATTEMPTS = 12

    def __init__(
        self,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        budget_path: str | None = None,
        priority: str = "core",
        policy: BudgetPolicy | None = None,
    ):
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": "trading-ai-paper/0.1"},
        )
        self._policy = policy or PIPELINE_POLICY
        self._budget_path = budget_path
        self._budget: sqlite3.Connection | None = None
        self._priority = priority

    def _budget_conn(self) -> sqlite3.Connection | None:
        if self._budget_path is None:
            return None
        if self._budget is None:
            self._budget = open_budget(self._budget_path, self._policy)
        return self._budget

    async def close(self) -> None:
        await self._client.aclose()
        if self._budget is not None:
            self._budget.close()

    async def _spend(self) -> None:
        """Wait for the budget, bounded. With no budget configured this does nothing and touches no file."""
        if self._budget_path is None:
            return
        attempts = self.SCAN_ATTEMPTS if self._priority == SCAN else self.CORE_ATTEMPTS
        try:
            conn = self._budget_conn()
            if conn is None:
                return
            for _ in range(attempts):
                grant = acquire(conn, self._priority, self._policy)
                if grant.allowed:
                    return
                if grant.reason == "daily request cap reached":
                    raise MarketDataError("kraken budget: daily cap reached")
                await asyncio.sleep(min(max(grant.wait_s, 0.1), 5.0))
        except sqlite3.Error as exc:
            if self._policy.fail_open:
                log.warning("kraken budget storage failed (%s); live request proceeds unbudgeted", type(exc).__name__)
                return
            raise MarketDataError("kraken budget storage unavailable") from exc
        raise MarketDataError(f"kraken budget: {self._priority} request still throttled")

    async def _get(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        if endpoint not in ALLOWED_ENDPOINTS:
            raise MarketDataError(f"endpoint {endpoint!r} is not an allowed public endpoint")
        await self._spend()
        try:
            resp = await self._client.get(f"/{endpoint}", params=params)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise MarketDataError(f"{endpoint} request failed: {type(e).__name__}: {e}") from e
        if not isinstance(data, dict):
            raise MarketDataError("unexpected response type")
        return data

    async def ohlc(self, pair: str, interval: int, since: float | None = None) -> list[CandleRow]:
        params: dict[str, Any] = {"pair": pair, "interval": interval}
        if since is not None:
            params["since"] = int(since)
        return parse_ohlc(await self._get("OHLC", params))

    async def ticker(self, pair: str) -> Quote:
        return parse_ticker(await self._get("Ticker", {"pair": pair}))

    async def depth(self, pair: str, count: int) -> tuple[list[list[float]], list[list[float]]]:
        return parse_depth(await self._get("Depth", {"pair": pair, "count": count}))

    async def asset_pairs(self) -> dict[str, dict[str, Any]]:
        """All listed pairs: pair name -> metadata (altname, quote, status, ...)."""
        return _result_payload(await self._get("AssetPairs", {}))

    async def ticker_stats(self, pairs: list[str]) -> dict[str, TickerStats]:
        out: dict[str, TickerStats] = {}
        for i in range(0, len(pairs), TICKER_BATCH):
            chunk = pairs[i : i + TICKER_BATCH]
            out.update(parse_ticker_stats(await self._get("Ticker", {"pair": ",".join(chunk)})))
        return out

"""Read-only USD/INR reference rate from Frankfurter (ECB reference rates, no key).

Verified live 2026-11-13: GET https://api.frankfurter.dev/v1/latest?base=USD&symbols=INR ->
{"amount":1.0,"base":"USD","date":"2026-11-12","rates":{"INR":94.04}}. Historical: /v1/YYYY-MM-DD.
GET only; only `ALLOWED_HOST` and paths under `ALLOWED_PATH_PREFIXES`; redirects are not followed.
ECB publishes once per TARGET business day, so `date` can be a day or more behind today.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx

ALLOWED_HOST = "api.frankfurter.dev"
ALLOWED_PATH_PREFIXES = ("/v1/",)
BASE_URL = f"https://{ALLOWED_HOST}"
SOURCE = "ecb_via_frankfurter"
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class FxError(RuntimeError):
    pass


@dataclass(frozen=True)
class FxQuote:
    pair: str  # "USDINR"
    date: str  # the reference date the rate is for (YYYY-MM-DD)
    rate: float


def parse_rate(data: Any, base: str, quote: str) -> FxQuote:
    if not isinstance(data, dict) or data.get("base") != base:
        raise FxError("unexpected FX response")
    rates = data.get("rates")
    day = data.get("date")
    rate = rates.get(quote) if isinstance(rates, dict) else None
    if not isinstance(day, str):
        raise FxError("FX response has no date")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise FxError("FX response has a malformed date") from None
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not rate > 0:
        raise FxError(f"FX response has no valid {quote} rate")
    amount = data.get("amount", 1.0)
    if not isinstance(amount, (int, float)) or amount <= 0:
        raise FxError("FX response has a malformed amount")
    return FxQuote(pair=base + quote, date=day, rate=float(rate) / float(amount))


class FxClient:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        max_attempts: int = 3,
        backoff_s: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._max_attempts = max(1, max_attempts)
        self._backoff_s = backoff_s
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={"User-Agent": "trading-ai-paper/0.1", "Accept": "application/json"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def check_url(url: httpx.URL) -> None:
        if url.scheme != "https" or url.host != ALLOWED_HOST:
            raise FxError(f"refusing request to host {url.host!r}")
        if ".." in url.path or not any(url.path.startswith(p) for p in ALLOWED_PATH_PREFIXES):
            raise FxError(f"refusing request to path {url.path!r}")

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        url = httpx.URL(BASE_URL + path, params=params)
        self.check_url(url)
        last_err = "no attempt made"
        for attempt in range(self._max_attempts):
            try:
                resp = await self._client.get(url)
            except httpx.TimeoutException:
                last_err = "timeout"
            except httpx.HTTPError as e:
                last_err = type(e).__name__
            else:
                if resp.status_code == 200:
                    try:
                        return resp.json()
                    except ValueError:
                        raise FxError("FX response is not JSON") from None
                if resp.status_code not in _RETRY_STATUS:
                    raise FxError(f"fx {url.path}: HTTP {resp.status_code}")
                last_err = f"HTTP {resp.status_code}"
            if attempt + 1 < self._max_attempts:
                await self._sleep(self._backoff_s * 2**attempt)
        raise FxError(f"fx {url.path}: failed after {self._max_attempts} attempts ({last_err})")

    async def rate(self, base: str = "USD", quote: str = "INR", on: date | None = None) -> FxQuote:
        path = f"/v1/{on.isoformat()}" if on is not None else "/v1/latest"
        data = await self._get(path, {"base": base, "symbols": quote})
        return parse_rate(data, base, quote)

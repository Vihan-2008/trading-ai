"""Recovery: open positions survive a restart, pending exits fire once, and market data resumes."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import FillRow, MarketSnapshot, OrderIntent, Position
from trading_ai.core.timeutil import now_ts
from trading_ai.marketdata.kraken import KrakenPublicClient, MarketDataError
from trading_ai.marketdata.service import MarketDataService
from trading_ai.risk.limits import RiskLimits
from trading_ai.risk.service import RiskService

SYM = "BTC/USD"


async def _seed_losing_position(sf: SessionFactory) -> None:
    now = now_ts()
    async with sf() as s:
        s.add(
            MarketSnapshot(
                symbol=SYM,
                ts=now,
                bid=44_995.0,
                ask=45_005.0,
                last=45_000.0,
                bids=[[44_995.0, 5.0]],
                asks=[[45_005.0, 5.0]],
            )
        )
        s.add(Position(symbol=SYM, qty=0.1, avg_price=50_000.0, realized_pnl=0.0, updated_at=now))
        await s.commit()


async def test_pending_exit_survives_crash_and_fires_once(
    sf: SessionFactory, cfg: AppConfig, limits: RiskLimits
) -> None:
    await _seed_losing_position(sf)

    # Process A creates the exit, then "crashes" before processing it.
    before_crash = RiskService(cfg, sf, limits, "h")
    assert await before_crash.enqueue_protective_exits() == 1

    # Process B starts cold on the same database, as after a cloud restart.
    after_restart = RiskService(cfg, sf, limits, "h")
    assert await after_restart.enqueue_protective_exits() == 0  # no duplicate exit
    assert await after_restart.process_pending() == 1
    assert await after_restart.process_pending() == 0  # nothing left to process

    async with sf() as s:
        fills = list((await s.execute(select(FillRow))).scalars())
        intents = list((await s.execute(select(OrderIntent))).scalars())
        pos = await s.get(Position, SYM)
    assert len(fills) == 1  # exactly one simulated sell
    assert len(intents) == 1 and intents[0].status == "processed"
    assert pos is not None and pos.qty == 0.0


async def test_open_position_is_still_protected_after_restart(
    sf: SessionFactory, cfg: AppConfig, limits: RiskLimits
) -> None:
    await _seed_losing_position(sf)
    # Nothing was enqueued before the restart, so the new process must find the position itself.
    fresh = RiskService(cfg, sf, limits, "h")
    assert await fresh.enqueue_protective_exits() == 1


def _market_handler(fail_next: list[bool]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/OHLC"):
            return httpx.Response(200, text=json.dumps({"error": [], "result": {"XBTUSD": []}}))
        if fail_next and fail_next.pop():
            return httpx.Response(503, text="service unavailable")
        pair = request.url.params["pair"]
        if path.endswith("/Ticker"):
            body = {"result": {pair: {"a": ["50005", "1", "1"], "b": ["49995", "1", "1"],
                                       "c": ["50000", "0.1"], "v": ["0", "10"]}}}
        elif path.endswith("/Depth"):
            body = {"result": {pair: {"bids": [["49995", "1", "1"]],
                                       "asks": [["50005", "1", "1"]]}}}
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=json.dumps({"error": [], **body}))

    return handler


async def test_market_data_resumes_after_failed_request(
    sf: SessionFactory, cfg: AppConfig
) -> None:
    fail_next = [True]  # the next non-candle request returns HTTP 503
    client = KrakenPublicClient(transport=httpx.MockTransport(_market_handler(fail_next)))
    svc = MarketDataService(cfg, sf, client=client)
    try:
        with pytest.raises(MarketDataError):
            await svc.poll_once()  # outage: the poll fails and run_forever would back off
        await svc.poll_once()  # the service reconnects on the next poll, no restart needed
    finally:
        await client.close()

    async with sf() as s:
        snap = await s.get(MarketSnapshot, SYM)
    assert snap is not None and snap.bid > 0

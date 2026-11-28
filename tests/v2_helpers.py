"""Deterministic fixtures for v2 ledger / desk tests: fake clock, quotes, books."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import Candle, FxRate, Instrument, MarketSnapshot, Quote
from trading_ai.markets.fees import load_fee_schedules
from trading_ai.modes.config import InvestingConfig, TradingConfig
from trading_ai.modes.requests import request_setup
from trading_ai.risk.ledger_service import LedgerService
from trading_ai.risk.limits import load_limits

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_794_556_800.0  # 2026-11-13 08:00 UTC (a Friday)


class Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def ledger(cfg: AppConfig, sf: SessionFactory, clock: Clock, **kw: Any) -> LedgerService:
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    fees = load_fee_schedules(ROOT / "config" / "fee_schedules.yaml")
    return LedgerService(cfg, sf, limits, digest, fees, clock=clock, **kw)


def book_levels(mid: float, spread_bps: float = 2.0, depth: int = 10, size: float = 5.0) -> tuple[list, list]:
    half = mid * spread_bps / 2e4
    bids = [[mid - half - i * mid * 1e-4, size] for i in range(depth)]
    asks = [[mid + half + i * mid * 1e-4, size] for i in range(depth)]
    return bids, asks


async def set_crypto(sf: SessionFactory, symbol: str, mid: float, ts: float, interval: int = 5) -> None:
    bids, asks = book_levels(mid)
    async with sf() as s:
        await upsert(s, MarketSnapshot, [{"symbol": symbol, "ts": ts, "bid": bids[0][0], "ask": asks[0][0],
                                          "last": mid, "bids": bids, "asks": asks}],
                     ["symbol"], ["ts", "bid", "ask", "last", "bids", "asks"])
        await upsert(s, Candle, [{"symbol": symbol, "interval_min": interval, "ts": ts - ts % (interval * 60),
                                  "open": mid, "high": mid, "low": mid, "close": mid, "volume": 1.0}],
                     ["symbol", "interval_min", "ts"], ["open", "high", "low", "close", "volume"])
        await upsert(s, Instrument, [{"symbol": symbol, "market": "crypto", "currency": "USD", "source_id": symbol,
                                      "lot_size": 0.0, "active": True, "updated_at": ts,
                                      "liquidity": {"daily_value": 5e8, "price": mid, "spread_pct": 0.0002}}],
                     ["symbol"], ["liquidity", "updated_at"])
        await s.commit()


async def set_quote(sf: SessionFactory, symbol: str, market: str, last: float, ts: float, *,
                    bid: float | None = None, ask: float | None = None, kind: str = "iex_quote",
                    session_date: str | None = None, lot: float = 0.0, daily_value: float = 1e9) -> None:
    async with sf() as s:
        await upsert(s, Quote, [{"symbol": symbol, "ts": ts, "received_at": ts, "kind": kind, "bid": bid,
                                 "ask": ask, "last": last, "session_date": session_date,
                                 "source": "fixture"}],
                     ["symbol"], ["ts", "received_at", "kind", "bid", "ask", "last", "session_date"])
        await upsert(s, Instrument, [{"symbol": symbol, "market": market,
                                      "currency": "INR" if market == "in" else "USD", "source_id": symbol,
                                      "lot_size": lot, "active": True, "updated_at": ts,
                                      "liquidity": {"daily_value": daily_value, "price": last}}],
                     ["symbol"], ["liquidity", "updated_at", "lot_size"])
        await s.commit()


async def set_fx(sf: SessionFactory, rate: float, date: str = "2026-11-12") -> None:
    async with sf() as s:
        await upsert(s, FxRate, [{"pair": "USDINR", "date": date, "rate": rate, "source": "fixture",
                                  "fetched_at": T0}], ["pair", "date"], ["rate"])
        await s.commit()


def investing_cfg(assets: dict[str, float], **kw: Any) -> InvestingConfig:
    kw.setdefault("start_immediately", False)  # tests drive the calendar explicitly
    return InvestingConfig(assets=[{"symbol": k, "weight": v} for k, v in assets.items()], **kw)  # type: ignore[misc]


def trading_cfg(symbols: list[str], **kw: Any) -> TradingConfig:
    # Fixture candles move less than the 80 bps fee hurdle; tests of the desk pipeline turn the cost
    # gate off unless they test it (test_desk.py::test_cost_gate_stops_candidate_before_any_model_call).
    kw.setdefault("min_reward_cost_ratio", 0.0)
    return TradingConfig(symbols=symbols, **kw)


async def setup_books(sf: SessionFactory, books: list[dict[str, Any]], setup_id: str = "t1") -> None:
    async with sf() as s:
        await request_setup(s, setup_id, books)
        await s.commit()

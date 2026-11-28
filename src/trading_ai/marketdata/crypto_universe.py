"""The tracked universe: Kraken's listed USD spot pairs as `Instrument` rows, and the symbols books use.

`refresh_crypto_universe` upserts one Instrument per listed USD spot pair and marks pairs that are no
longer listed inactive. It never deletes rows and never decides eligibility: that is risk_limits.yaml.

`load_book_symbols` reads, for one market, the symbols named in each book's latest ModeConfig plus the
symbols held or with an open (pending/claimed) paper order. Both the Kraken feed and the stocks
service use it to decide what to poll.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update

from trading_ai.core.config import DiscoveryConfig
from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import Book, BookPosition, Instrument, ModeConfig, PaperOrder
from trading_ai.marketdata.discovery import PairSource, scan_all
from trading_ai.marketdata.kraken import TICKER_BATCH, TickerStats
from trading_ai.markets.catalog import market_of

OPEN_ORDER_STATUSES = ("pending", "claimed")
# Kraken asset codes that the rest of the system spells differently.
_BASE_ALIASES = {"XBT": "BTC", "XDG": "DOGE"}


@dataclass
class BookSymbols:
    trading: dict[str, str] = field(default_factory=dict)  # symbol -> timeframe ("15m"|"1h"|"4h"|"1d")
    investing: set[str] = field(default_factory=set)
    held: set[str] = field(default_factory=set)  # non-zero positions or open paper orders

    @property
    def configured(self) -> set[str]:
        return set(self.trading) | self.investing

    def ordered(self) -> list[str]:
        """Held/open-order symbols first (they need prices most), then trading, then investing."""
        seen: dict[str, None] = {}
        for group in (sorted(self.held), sorted(self.trading), sorted(self.investing)):
            for s in group:
                seen.setdefault(s, None)
        return list(seen)


async def load_book_symbols(sf: SessionFactory, market: str) -> BookSymbols:
    out = BookSymbols()
    async with sf() as s:
        disabled = {
            b for b in (await s.execute(select(Book.id).where(Book.status == "disabled"))).scalars()
        }
        rows = (
            await s.execute(
                select(ModeConfig.book_id, ModeConfig.version, ModeConfig.config).where(
                    ModeConfig.book_id.like(f"%:{market}")
                )
            )
        ).all()
        latest: dict[str, tuple[int, Any]] = {}
        for book_id, version, config in rows:
            if book_id not in latest or version > latest[book_id][0]:
                latest[book_id] = (version, config)
        for book_id, (_, config) in latest.items():
            if book_id in disabled or not isinstance(config, dict):
                continue
            if config.get("kind") == "trading":
                raw_tf = config.get("timeframe")
                tf = raw_tf if isinstance(raw_tf, str) else "1h"
                for sym in config.get("symbols") or []:
                    if isinstance(sym, str) and market_of(sym) == market:
                        out.trading[sym] = tf
            elif config.get("kind") == "investing":
                for asset in config.get("assets") or []:
                    sym = asset.get("symbol") if isinstance(asset, dict) else None
                    if isinstance(sym, str) and market_of(sym) == market:
                        out.investing.add(sym)
        held = (
            await s.execute(select(BookPosition.symbol).where(BookPosition.qty != 0))
        ).scalars()
        pending = (
            await s.execute(
                select(PaperOrder.symbol).where(PaperOrder.status.in_(OPEN_ORDER_STATUSES))
            )
        ).scalars()
        out.held = {sym for sym in [*held, *pending] if market_of(sym) == market}
    return out


def kraken_symbol(wsname: str) -> str:
    """Kraken wsname "XBT/USD" -> system symbol "BTC/USD"."""
    base, _, quote = wsname.partition("/")
    base = _BASE_ALIASES.get(base.upper(), base.upper())
    return f"{base}/{quote.upper()}"


class _RecordingSource:
    """Passes calls through to the client, keeps the ticker stats (so prices can be stored too) and
    spaces Ticker batches `pace_s` apart to stay well inside Kraken's public rate limits."""

    def __init__(self, inner: PairSource, pace_s: float,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.inner = inner
        self.pace_s = pace_s
        self.sleep = sleep
        self.stats: dict[str, TickerStats] = {}

    async def asset_pairs(self) -> dict[str, dict[str, Any]]:
        return await self.inner.asset_pairs()

    async def ticker_stats(self, pairs: list[str]) -> dict[str, TickerStats]:
        out: dict[str, TickerStats] = {}
        for i in range(0, len(pairs), TICKER_BATCH):
            if i and self.pace_s > 0:
                await self.sleep(self.pace_s)
            out.update(await self.inner.ticker_stats(pairs[i : i + TICKER_BATCH]))
        self.stats = out
        return out


async def refresh_crypto_universe(
    client: PairSource, sf: SessionFactory, discovery_cfg: DiscoveryConfig, now: float,
    *, pace_s: float = 0.0,
) -> int:
    """Upsert an Instrument for every listed USD spot pair; mark unlisted ones inactive. Returns the
    number of pairs upserted. Uses `discovery.scan_all` (the untruncated form of `scan`, so the top_n
    display cap cannot deactivate real pairs). Raises if Kraken returns an empty listing, so a bad
    response can never deactivate the whole universe.

    `liquidity.kraken_key` keeps Kraken's result key for the pair (e.g. "XXBTZUSD" for altname
    "XBTUSD"), so a batched Ticker response can be matched back to the pair."""
    src = _RecordingSource(client, pace_s)
    reports, _ = await scan_all(src, discovery_cfg)
    quote = discovery_cfg.quote.upper()
    rows: list[dict[str, Any]] = []
    for r in reports:
        if not r.wsname.upper().endswith("/" + quote) or r.altname.endswith(".d"):
            continue  # other quote currencies that merely end in "USD" (e.g. TUSD), dark pools
        st = src.stats.get(r.altname) or src.stats.get(r.pair)
        rows.append(
            {
                "symbol": kraken_symbol(r.wsname),
                "market": "crypto",
                "currency": quote[:3],
                "name": r.wsname,
                "source_id": r.altname,
                "isin": None,
                "lot_size": 0.0,
                "active": r.status == "online",
                "liquidity": {
                    "daily_value": r.quote_volume_24h,
                    "spread_pct": r.spread_pct,
                    "price": st.last if st is not None and st.last > 0 else None,
                    "as_of": now,
                    "status": r.status,
                    "kraken_key": r.pair,
                },
                "updated_at": now,
            }
        )
    if not rows:
        raise RuntimeError("kraken returned no USD spot pairs; universe left unchanged")
    by_symbol: dict[str, dict[str, Any]] = {}
    for row in rows:  # two pairs mapping to one symbol: keep the online one
        prev = by_symbol.get(row["symbol"])
        if prev is None or (row["active"] and not prev["active"]):
            by_symbol[row["symbol"]] = row
    async with sf() as s:
        await upsert(
            s,
            Instrument,
            list(by_symbol.values()),
            index_elements=["symbol"],
            update_cols=["market", "currency", "name", "source_id", "lot_size", "active", "liquidity",
                         "updated_at"],
        )
        await s.execute(
            update(Instrument)
            .where(Instrument.market == "crypto", Instrument.symbol.not_in(list(by_symbol)))
            .values(active=False, updated_at=now)
        )
        await s.commit()
    return len(by_symbol)

"""Market data service: polls public quotes/books/candles and stores them.

Polled set = configured symbols (app.yaml, unchanged behaviour: snapshot every poll, 5-minute candles
every 60 s) + "extra" crypto symbols that books use: symbols in the latest ModeConfig of crypto books
and symbols held or with an open paper order, capped at markets.crypto_max_tracked in total. The Kraken
pair for an extra symbol comes from Instrument.source_id (kept by the universe refresh).

Kraken's public endpoints are rate limited, so extras are polled conservatively:
  * snapshots: at most EXTRA_DEPTH_PER_POLL extras per poll, oldest first, with ONE batched Ticker call
    for their last prices plus one Depth call each;
  * candles: at most EXTRA_OHLC_PER_POLL OHLC calls per poll, oldest first. Extras get the configured
    candle interval once per interval period; trading:crypto symbols also get their timeframe interval
    (15m->15, 1h->60, 4h->240, 1d->1440) and investing:crypto symbols get 1440, each at most once per
    interval period (configured symbols included).
With many extras, each extra's book is refreshed every ceil(n / EXTRA_DEPTH_PER_POLL) polls.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import func, select

from trading_ai.core.config import AppConfig, SymbolConfig
from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import Candle, Instrument, MarketSnapshot
from trading_ai.core.ops import beat, report_incident
from trading_ai.core.timeutil import now_ts
from trading_ai.marketdata.crypto_universe import load_book_symbols, refresh_crypto_universe
from trading_ai.marketdata.kraken import KrakenPublicClient, MarketDataError, TickerStats

log = logging.getLogger(__name__)
SERVICE = "marketdata"
TIMEFRAME_MINUTES = {"15m": 15, "1h": 60, "4h": 240, "1d": 1440}
EXTRA_DEPTH_PER_POLL = 4
EXTRA_OHLC_PER_POLL = 3
UNIVERSE_PACE_S = 2.0  # runs in the background beside the price poll: stay well inside public rate limits
# Daily history for the most traded crypto pairs, so automatic selection can rank on a month of
# traded value (one day is noisy) and weight by real volatility. One OHLC call each, after a refresh.
DAILY_HISTORY_TOP = 25
UNIVERSE_RETRY_S = 1800.0


class MarketDataService:
    def __init__(
        self, cfg: AppConfig, sf: SessionFactory, client: KrakenPublicClient | None = None
    ):
        self.cfg = cfg
        self.md = cfg.market_data
        self.sf = sf
        self.client = client or KrakenPublicClient(timeout=self.md.request_timeout_seconds)
        self._last_ohlc_poll: dict[str, float] = {}
        self._last_extra_ohlc: dict[tuple[str, int], float] = {}
        self._last_extra_snap: dict[str, float] = {}
        self._consecutive_errors = 0
        self._extra_error_streak = 0
        self._next_universe_refresh = 0.0
        self._universe_task: asyncio.Task[int | None] | None = None
        self.tracked_symbols: list[str] = list(self.md.symbol_names)

    async def last_candle_ts(self, symbol: str, interval: int | None = None) -> float | None:
        async with self.sf() as s:
            return (
                await s.execute(
                    select(func.max(Candle.ts)).where(
                        Candle.symbol == symbol,
                        Candle.interval_min == (interval or self.md.candle_interval_minutes),
                    )
                )
            ).scalar()

    async def sync_candles(
        self, sym: SymbolConfig, full: bool = False, interval: int | None = None
    ) -> int:
        interval = interval or self.md.candle_interval_minutes
        last = None if full else await self.last_candle_ts(sym.symbol, interval)
        rows = await self.client.ohlc(sym.kraken_pair, interval, since=last)
        valid = [r for r in rows if r.is_valid()]
        if len(valid) != len(rows):
            await report_incident(
                self.sf,
                SERVICE,
                "warning",
                "bad_candles",
                f"{sym.symbol}: dropped {len(rows) - len(valid)} invalid candles",
            )
        if last is not None and valid:
            gap = valid[0].ts - last
            if gap > interval * 60 * 3:
                await report_incident(
                    self.sf,
                    SERVICE,
                    "warning",
                    "candle_gap",
                    f"{sym.symbol}: gap of {gap / 60:.0f} min in {interval}m candle history",
                    {"from": last, "to": valid[0].ts, "interval": interval},
                )
        async with self.sf() as s:
            await upsert(
                s,
                Candle,
                [
                    {
                        "symbol": sym.symbol,
                        "interval_min": interval,
                        "ts": r.ts,
                        "open": r.open,
                        "high": r.high,
                        "low": r.low,
                        "close": r.close,
                        "volume": r.volume,
                    }
                    for r in valid
                ],
                index_elements=["symbol", "interval_min", "ts"],
                update_cols=["open", "high", "low", "close", "volume"],
            )
            await s.commit()
        return len(valid)

    async def _store_snapshot(
        self, sym: SymbolConfig, last: float, bids: list[list[float]], asks: list[list[float]]
    ) -> None:
        if not bids or not asks:
            raise MarketDataError(f"{sym.symbol}: empty order book")
        bid, ask = bids[0][0], asks[0][0]
        if bid <= 0 or ask <= 0 or ask < bid:
            raise MarketDataError(f"{sym.symbol}: crossed/invalid book bid={bid} ask={ask}")
        async with self.sf() as s:
            await upsert(
                s,
                MarketSnapshot,
                [
                    {
                        "symbol": sym.symbol,
                        "ts": now_ts(),
                        "bid": bid,
                        "ask": ask,
                        "last": last,
                        "bids": bids,
                        "asks": asks,
                    }
                ],
                index_elements=["symbol"],
                update_cols=["ts", "bid", "ask", "last", "bids", "asks"],
            )
            await s.commit()

    async def sync_snapshot(self, sym: SymbolConfig) -> None:
        quote = await self.client.ticker(sym.kraken_pair)
        bids, asks = await self.client.depth(sym.kraken_pair, self.md.book_depth)
        await self._store_snapshot(sym, quote.last, bids, asks)

    # ------------------------------------------------------------------ dynamic symbol set

    async def tracked(self) -> tuple[list[SymbolConfig], dict[str, set[int]], dict[str, str]]:
        """(extra symbols to poll, extra candle intervals per symbol, Kraken Ticker result keys).

        Extras are crypto symbols that books use but app.yaml does not list, ordered held/open-order
        first, then trading, then investing, capped so the total stays <= crypto_max_tracked.
        Symbols with no active Instrument row (so no known Kraken pair) are skipped."""
        configured = {s.symbol: s.kraken_pair for s in self.md.symbols}
        bs = await load_book_symbols(self.sf, "crypto")
        base = self.md.candle_interval_minutes
        intervals: dict[str, set[int]] = {}
        for sym, tf in bs.trading.items():
            intervals.setdefault(sym, set()).add(TIMEFRAME_MINUTES.get(tf, 60))
        for sym in bs.investing:
            intervals.setdefault(sym, set()).add(1440)
        for ivs in intervals.values():
            ivs.discard(base)

        candidates = [s for s in bs.ordered() if s not in configured]
        pairs: dict[str, str] = {}
        keys: dict[str, str] = {}
        if candidates:
            async with self.sf() as s:
                for sym, source_id, liq in (
                    await s.execute(
                        select(Instrument.symbol, Instrument.source_id, Instrument.liquidity).where(
                            Instrument.market == "crypto",
                            Instrument.active.is_(True),
                            Instrument.symbol.in_(candidates),
                        )
                    )
                ):
                    if source_id:
                        pairs[sym] = source_id
                        if isinstance(liq, dict) and isinstance(liq.get("kraken_key"), str):
                            keys[source_id] = liq["kraken_key"]
        cap = max(0, self.cfg.markets.crypto_max_tracked - len(configured))
        extras = [SymbolConfig(symbol=s, kraken_pair=pairs[s]) for s in candidates if s in pairs][:cap]
        polled = set(configured) | {e.symbol for e in extras}
        self.tracked_symbols = list(configured) + [e.symbol for e in extras]
        return extras, {s: ivs for s, ivs in intervals.items() if s in polled and ivs}, keys

    async def _poll_extras(self, now: float) -> list[str]:
        """Poll book-driven symbols and extra intervals. Returns per-symbol error strings."""
        extras, intervals, keys = await self.tracked()
        errors: list[str] = []
        by_symbol = {s.symbol: s for s in (*self.md.symbols, *extras)}

        due = sorted(extras, key=lambda x: self._last_extra_snap.get(x.symbol, 0.0))[:EXTRA_DEPTH_PER_POLL]
        if due:
            stats: dict[str, TickerStats] = {}
            try:
                stats = await self.client.ticker_stats([x.kraken_pair for x in due])
            except MarketDataError as e:
                errors.append(f"batched ticker: {e}")
            for x in due:
                self._last_extra_snap[x.symbol] = now
                try:
                    st = stats.get(x.kraken_pair) or stats.get(keys.get(x.kraken_pair, ""))
                    last = st.last if st is not None else (await self.client.ticker(x.kraken_pair)).last
                    bids, asks = await self.client.depth(x.kraken_pair, self.md.book_depth)
                    await self._store_snapshot(x, last, bids, asks)
                except MarketDataError as e:
                    errors.append(f"{x.symbol}: {e}")

        base = self.md.candle_interval_minutes
        jobs: list[tuple[float, SymbolConfig, int]] = []
        for x in extras:
            jobs.append((self._last_extra_ohlc.get((x.symbol, base), 0.0), x, base))
        for sym, ivs in intervals.items():
            for iv in ivs:
                jobs.append((self._last_extra_ohlc.get((sym, iv), 0.0), by_symbol[sym], iv))
        ready = sorted(
            (j for j in jobs if now - j[0] >= j[2] * 60), key=lambda j: (j[0], j[1].symbol, j[2])
        )
        for _, sym_cfg, iv in ready[:EXTRA_OHLC_PER_POLL]:
            self._last_extra_ohlc[(sym_cfg.symbol, iv)] = now
            try:
                await self.sync_candles(sym_cfg, interval=iv)
            except MarketDataError as e:
                errors.append(f"{sym_cfg.symbol} {iv}m candles: {e}")
        return errors

    async def poll_once(self) -> None:
        now = now_ts()
        for sym in self.md.symbols:
            await self.sync_snapshot(sym)
            if now - self._last_ohlc_poll.get(sym.symbol, 0) >= 60:
                await self.sync_candles(sym)
                self._last_ohlc_poll[sym.symbol] = now
        # Book-driven symbols never break the configured feed: their errors become incidents.
        try:
            errors = await self._poll_extras(now)
        except Exception as e:
            errors = [f"{type(e).__name__}: {e}"]
        if errors:
            self._extra_error_streak += 1
            if self._extra_error_streak in (1, 20) or self._extra_error_streak % 240 == 0:
                await report_incident(
                    self.sf, SERVICE, "warning", "market_data_extra_error",
                    "; ".join(errors)[:1000], {"streak": self._extra_error_streak},
                )
        else:
            self._extra_error_streak = 0

    async def maybe_refresh_universe(self, now: float) -> int | None:
        """Refresh the crypto Instrument universe every crypto_universe_refresh_hours (and on the
        first call). Failures are incidents and retried after UNIVERSE_RETRY_S."""
        if now < self._next_universe_refresh and self._universe_task is None:
            return None
        try:
            n = await refresh_crypto_universe(
                self.client, self.sf, self.md.discovery, now, pace_s=UNIVERSE_PACE_S
            )
        except Exception as e:
            self._next_universe_refresh = now + UNIVERSE_RETRY_S
            await report_incident(self.sf, SERVICE, "warning", "universe_refresh_failed", str(e)[:500])
            return None
        self._next_universe_refresh = now + self.cfg.markets.crypto_universe_refresh_hours * 3600
        log.info("crypto universe refreshed: %d USD pairs", n)
        try:
            stored = await self.sync_daily_history()
            log.info("daily history stored for %d crypto pairs", stored)
        except Exception as e:  # history is a ranking aid; prices keep flowing without it
            await report_incident(self.sf, SERVICE, "warning", "daily_history_failed", str(e)[:500])
        return n

    def start_universe_refresh(self, now: float) -> None:
        """Run the (slow, paced) universe refresh + daily history in the background, so the price
        poll keeps running. A long blocking refresh made prices look stale and paused trading."""
        if self._universe_task is not None and not self._universe_task.done():
            return
        if now < self._next_universe_refresh:
            return
        self._next_universe_refresh = now + UNIVERSE_RETRY_S  # moved further out once it succeeds
        self._universe_task = asyncio.create_task(self.maybe_refresh_universe(now))

    async def sync_daily_history(self, top: int = DAILY_HISTORY_TOP) -> int:
        """Daily candles (Kraken public OHLC, interval 1440, up to 720 days) for the `top` crypto
        pairs by 24h traded value. Paced; runs in the background task with the universe refresh."""
        from trading_ai.modes.auto import EXCLUDED_BASES

        async with self.sf() as s:
            rows = list((await s.execute(select(Instrument).where(
                Instrument.market == "crypto", Instrument.active.is_(True)))).scalars())
        def value(i: Instrument) -> float:
            try:
                return float((i.liquidity or {}).get("daily_value") or 0.0)
            except (TypeError, ValueError):
                return 0.0
        pick = [i for i in sorted(rows, key=value, reverse=True)
                if i.symbol.split("/", 1)[0] not in EXCLUDED_BASES and value(i) > 0][:top]
        done = 0
        for k, inst in enumerate(pick):
            if k:
                await asyncio.sleep(UNIVERSE_PACE_S)
            await self.sync_candles(SymbolConfig(symbol=inst.symbol, kraken_pair=inst.source_id), interval=1440)
            done += 1
        return done

    async def backfill(self) -> dict[str, int]:
        return {sym.symbol: await self.sync_candles(sym, full=True) for sym in self.md.symbols}

    def _beat_info(self) -> dict[str, Any]:
        return {"tracked": len(self.tracked_symbols), "extra_error_streak": self._extra_error_streak}

    async def run_forever(self) -> None:
        log.info("market data service started (public endpoints only)")
        await self.backfill_safe()
        while True:
            try:
                self.start_universe_refresh(now_ts())
                await self.poll_once()
                self._consecutive_errors = 0
                await beat(self.sf, SERVICE, info=self._beat_info())
                await asyncio.sleep(self.md.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # recover: log, back off, keep going
                self._consecutive_errors += 1
                backoff = min(300, self.md.poll_seconds * 2 ** min(self._consecutive_errors, 5))
                await report_incident(
                    self.sf,
                    SERVICE,
                    "error" if self._consecutive_errors > 3 else "warning",
                    "market_data_error",
                    str(e),
                    {"consecutive": self._consecutive_errors},
                )
                await beat(self.sf, SERVICE, status="degraded", info={"error": str(e)[:200]})
                await asyncio.sleep(backoff)

    async def backfill_safe(self) -> None:
        try:
            counts = await self.backfill()
            log.info("backfilled candles: %s", counts)
        except Exception as e:
            await report_incident(self.sf, SERVICE, "warning", "backfill_failed", str(e))

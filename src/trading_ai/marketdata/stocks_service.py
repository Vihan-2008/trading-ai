"""Stocks market-data service: US quotes/bars/EOD (Tiingo), NSE end-of-day (bhavcopy), USD/INR (ECB).

Read-only. Nothing here places or simulates orders; it only writes market data tables
(Instrument, Quote, Candle, FxRate, CorporateAction), incidents and its heartbeat ("stocks").

Timestamp conventions (all epoch seconds, UTC):
  * Candle.ts is the candle OPEN time. Daily candles (interval 1440) use the exchange session open:
    09:30 America/New_York for US, 09:15 Asia/Kolkata for NSE.
  * Quote.ts is when the price was valid at the venue (from the payload / the session close), never
    the time we fetched it; Quote.received_at is the fetch time.
  * Tiingo IEX intraday bars: the bar `date` is ASSUMED to be the bar's start time (Tiingo's docs show
    the first regular-session bar stamped 09:30 ET). Not verified live (no key here). Bars whose end
    (date + 1h) is still in the future are dropped so a forming bar is never stored as closed.

US daily candles use Tiingo's ADJUSTED OHLC and volume, so indicators computed on the series are
split- and dividend-safe. Each EOD fetch re-reads the last EOD_LOOKBACK_DAYS and overwrites them, so a
new split re-adjusts the stored window. Liquidity uses RAW close * volume (what actually traded).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory, insert_ignore, upsert
from trading_ai.core.models import Candle, CorporateAction, FxRate, Instrument, Quote
from trading_ai.core.ops import beat, report_incident
from trading_ai.core.settings import Settings
from trading_ai.marketdata.crypto_universe import load_book_symbols
from trading_ai.marketdata.fx import SOURCE as FX_SOURCE
from trading_ai.marketdata.fx import FxClient
from trading_ai.marketdata.nse import (
    IST,
    SESSION_CLOSE,
    SESSION_OPEN,
    BhavRow,
    NseClient,
    session_epoch,
)
from trading_ai.marketdata.smartmoney import strong_tips
from trading_ai.marketdata.tiingo import (
    EodBar,
    TiingoBudgetExhausted,
    TiingoClient,
    TiingoError,
    to_ticker,
)
from trading_ai.markets.catalog import session_date, session_open

log = logging.getLogger(__name__)
SERVICE = "stocks"
NY = ZoneInfo("America/New_York")
US_OPEN = dtime(9, 30)
US_CLOSE = dtime(16, 0)
US_EOD_READY = dtime(18, 0)  # assumption: Tiingo EOD for the day is complete by 18:00 ET
EOD_LOOKBACK_DAYS = 400
EOD_RETRY_S = 2 * 3600
LIQUIDITY_SESSIONS = 20
BAR_LOOKBACK_DAYS = 5
BAR_BACKFILL_DAYS = 30  # first fetch for a symbol with too few stored hourly bars
BAR_BACKFILL_MIN = 70  # the desk needs 60 closed hourly candles; keep a margin
QUOTE_BUDGET_RESERVE = 5  # hourly requests kept back for metadata / bars
META_RETRY_S = 86400
NSE_BACKFILL_SESSIONS = 60
NSE_WALKBACK_DAYS = 5
NSE_RETRY_S = 3600
NSE_ERROR_RETRY_S = 1800
NSE_PREV_MAX_AGE_S = 10 * 86400  # a stored close older than this is not "the previous session"
FX_ERROR_RETRY_S = 3600
SPLIT_RATIOS = (1.5, 2.0, 3.0, 4.0, 5.0, 10.0)
SPLIT_TOLERANCE = 0.02
PREV_CLOSE_TOLERANCE = 0.01
SYSTEMIC_MIN = 5  # more mismatching symbols than this AND ...
SYSTEMIC_SHARE = 0.02  # ... more than 2% of comparable symbols = missing session, not corporate actions
STEP_SECONDS = 30
CHUNK = 400


@dataclass
class MarketStatus:
    status: str = "starting"  # ok | degraded | unavailable | disabled
    reason: str = ""
    last_success: float | None = None
    symbols: int = 0

    def set(self, status: str, reason: str = "") -> None:
        self.status, self.reason = status, reason[:200]

    def info(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "last_success": self.last_success,
                "symbols": self.symbols}


def match_split_ratio(ratio: float) -> float | None:
    """A whole split/bonus ratio within SPLIT_TOLERANCE of `ratio` (or its inverse for a
    consolidation), expressed as new shares per old share; None if nothing matches."""
    for c in SPLIT_RATIOS:
        if abs(ratio / c - 1) <= SPLIT_TOLERANCE:
            return c
        if abs(ratio * c - 1) <= SPLIT_TOLERANCE:
            return 1 / c
    return None


def _chunks(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    return [rows[i : i + CHUNK] for i in range(0, len(rows), CHUNK)]


class StocksService:
    def __init__(
        self,
        cfg: AppConfig,
        sf: SessionFactory,
        settings: Settings,
        tiingo: TiingoClient | None = None,
        nse: NseClient | None = None,
        fx: FxClient | None = None,
        clock: Callable[[], float] = time.time,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        nse_backfill_sessions: int = NSE_BACKFILL_SESSIONS,
        nse_request_gap_s: float = 1.0,
    ):
        self.cfg = cfg
        self.mk = cfg.markets
        self.sm = cfg.smart_money
        self.sf = sf
        if tiingo is None and settings.tiingo_api_key is not None:
            tiingo = TiingoClient(settings.tiingo_api_key, budget=_shared_budget(settings))
        self.tiingo = tiingo
        self.nse = nse or NseClient()
        self.fx = fx or FxClient()
        self.clock = clock
        self._sleep = sleep
        self.nse_backfill_sessions = nse_backfill_sessions
        self.nse_request_gap_s = nse_request_gap_s
        self.status = {m: MarketStatus() for m in ("us", "in", "fx")}
        # US scheduling state (in memory; a restart re-fetches at most once per kind)
        self._us_last_quote = 0.0
        self._us_final_quote = ""
        self._us_last_bars: dict[str, float] = {}
        self._us_final_bars: dict[str, str] = {}
        # symbol -> (session date, attempts, next try, have that session's bar)
        self._us_eod: dict[str, tuple[str, int, float, bool]] = {}
        self._us_meta_failed: dict[str, float] = {}
        # first daily history for symbols that have none: universe bars wait here until all are in
        self._us_seed_bars: dict[str, list[EodBar]] = {}
        self._us_hist_failed: dict[str, float] = {}
        # India / FX
        self._in_done = ""
        self._in_next_try = 0.0
        self._fx_done = ""
        self._fx_next_try = 0.0

    async def close(self) -> None:
        for c in (self.tiingo, self.nse, self.fx):
            if c is not None:
                await c.close()

    def _redact(self, text: str) -> str:
        return self.tiingo.redact(text) if self.tiingo is not None else text

    # ------------------------------------------------------------------ loop

    async def step(self) -> dict[str, dict[str, Any]]:
        now = self.clock()
        await self._step_us(now)
        await self._step_in(now)
        await self._step_fx(now)
        info = {m: st.info() for m, st in self.status.items()}
        overall = "degraded" if any(st.status == "degraded" for st in self.status.values()) else "ok"
        await beat(self.sf, SERVICE, status=overall, info=info)
        return info

    async def run_forever(self) -> None:
        log.info("stocks market data service started (read-only feeds)")
        try:
            while True:
                keepalive = asyncio.create_task(self._keepalive())
                try:
                    await self.step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # never die on one bad step
                    msg = self._redact(f"{type(e).__name__}: {e}")
                    await report_incident(self.sf, SERVICE, "warning", "stocks_step_error", msg)
                    await beat(self.sf, SERVICE, status="degraded", info={"error": msg[:200]})
                finally:
                    keepalive.cancel()
                await asyncio.sleep(STEP_SECONDS)
        finally:
            await self.close()

    async def _keepalive(self, every_s: float = 30.0) -> None:
        """Heartbeat while a long step runs (the first NSE backfill takes minutes), so the supervisor's
        stale-heartbeat restart never kills a healthy backfill and starts it over."""
        while True:
            await asyncio.sleep(every_s)
            await beat(self.sf, SERVICE, status="working", info={m: st.info() for m, st in self.status.items()})

    # ------------------------------------------------------------------ US

    def _quote_interval(self, n_bar_symbols: int) -> float:
        per_hour = getattr(getattr(self.tiingo, "budget", None), "per_hour", 45)
        spare = max(1, per_hour - n_bar_symbols - QUOTE_BUDGET_RESERVE)
        return max(float(self.mk.us_poll_seconds), 3600.0 / spare)

    async def _step_us(self, now: float) -> None:
        st = self.status["us"]
        if not self.mk.us_enabled:
            st.set("disabled", "markets.us_enabled is false")
            return
        if self.tiingo is None:
            st.set("unavailable", "TIINGO_API_KEY not set")
            return
        bs = await load_book_symbols(self.sf, "us")
        tickers: dict[str, str] = {}  # tiingo ticker -> symbol
        for sym in bs.ordered():
            if len(tickers) >= self.mk.us_max_symbols:
                break
            try:
                tickers[to_ticker(sym)] = sym
            except TiingoError:
                log.warning("skipping malformed US symbol %r", sym[:24])
        st.symbols = len(tickers)
        book = list(tickers.values())
        seeds: list[str] = []  # universe candidates: daily history only, never quotes or bars
        # plus symbols that politicians and big institutions have clearly been buying (smart-money tips)
        tipped = await strong_tips(self.sf, "us", self.sm.max_extra_candidates) if self.sm.enabled else []
        for sym in [*self.mk.us_universe, *tipped]:
            try:
                if to_ticker(sym) not in tickers and sym not in seeds:
                    seeds.append(sym)
            except TiingoError:
                log.warning("skipping malformed US universe symbol %r", sym[:24])
        if not tickers and not seeds:
            st.set("ok", "no US symbols in any book")
            return
        errors: list[str] = []
        try:
            local = datetime.fromtimestamp(now, NY)
            sdate = local.date().isoformat()
            weekday = local.weekday() < 5
            is_open = session_open("us", now)
            after_close = weekday and local.time() >= US_CLOSE
            no_history = set(await self._us_missing_history(book + seeds))
            await self._ensure_us_instruments(tickers, now, errors)

            bar_syms = [s for s in tickers.values() if s in bs.trading]
            if is_open and now - self._us_last_quote >= self._quote_interval(len(bar_syms)):
                await self._us_quotes(tickers, now)
                self._us_last_quote = now
            elif after_close and self._us_final_quote != sdate:
                await self._us_quotes(tickers, now)
                self._us_final_quote = sdate

            for sym in bar_syms:
                hourly = is_open and now - self._us_last_bars.get(sym, 0.0) >= 3600
                final = after_close and self._us_final_bars.get(sym) != sdate
                if hourly or final:
                    await self._guarded(errors, sym, self._us_bars(sym, local.date(), now))
                    self._us_last_bars[sym] = now
                    if final:
                        self._us_final_bars[sym] = sdate

            if weekday and local.time() >= US_EOD_READY:
                # universe symbols still without history are left to the bootstrap below
                for sym in book + [s for s in seeds if s not in no_history]:
                    # At most 2 attempts per session date (EOD_RETRY_S apart); stop once today's bar is in.
                    day, attempts, next_try, have = self._us_eod.get(sym, ("", 0, 0.0, False))
                    if day != sdate:
                        attempts, next_try, have = 0, 0.0, False
                    if have or attempts >= 2 or now < next_try:
                        continue
                    ok = await self._guarded(errors, sym, self._us_eod_fetch(sym, local.date(), now))
                    self._us_eod[sym] = (sdate, attempts + 1, now + EOD_RETRY_S, ok is True)
            if no_history:
                await self._us_bootstrap(book, seeds, local.date(), now, errors)
        except TiingoBudgetExhausted as e:
            st.set("degraded", str(e))
            return
        except Exception as e:
            msg = self._redact(f"{type(e).__name__}: {e}")
            st.set("degraded", msg)
            await report_incident(self.sf, SERVICE, "warning", "us_feed_error", msg)
            return
        if errors:
            st.set("degraded", "; ".join(errors)[:200])
        else:
            st.set("ok")
        st.last_success = now

    async def _guarded(self, errors: list[str], sym: str, coro: Awaitable[Any]) -> Any:
        """Run one per-symbol fetch. Budget exhaustion propagates; other Tiingo errors are noted."""
        try:
            return await coro
        except TiingoBudgetExhausted:
            raise
        except TiingoError as e:
            errors.append(f"{sym}: {self._redact(str(e))}")
            return None

    def _hour_left(self) -> int:
        budget = getattr(self.tiingo, "budget", None)
        return budget.remaining()[0] if budget is not None else 1_000_000

    async def _us_missing_history(self, syms: list[str]) -> list[str]:
        """Symbols with no stored daily liquidity yet (never fetched, or only metadata so far)."""
        if not syms:
            return []
        async with self.sf() as s:
            rows = (await s.execute(select(Instrument.symbol, Instrument.liquidity)
                                    .where(Instrument.symbol.in_(syms)))).all()
        liq: dict[str, Any] = {sym: value for sym, value in rows}
        return [x for x in syms if not (isinstance(liq.get(x), dict) and liq[x].get("daily_value"))]

    async def _us_bootstrap(self, book: list[str], seeds: list[str], today: date, now: float,
                            errors: list[str]) -> None:
        """First daily history for symbols that have none, fetched straight away on any day or hour
        instead of waiting for the evening refresh, so automatic books have candidates to choose from.

        A book symbol is stored as soon as it arrives. Universe symbols are held in memory and stored
        together once every one has been tried (failures included), so an automatic pick never runs on
        half a universe. Live data comes first: this stops while the hourly budget is down to
        QUOTE_BUDGET_RESERVE, and a symbol that failed waits META_RETRY_S before another request."""
        assert self.tiingo is not None
        start = (today - timedelta(days=EOD_LOOKBACK_DAYS)).isoformat()
        missing = await self._us_missing_history(book + seeds)
        in_book = set(book)

        def failed_recently(sym: str) -> bool:
            return now - self._us_hist_failed.get(sym, -META_RETRY_S) < META_RETRY_S

        for sym in missing:
            if sym in self._us_seed_bars or failed_recently(sym):
                continue
            if self._hour_left() <= QUOTE_BUDGET_RESERVE:
                break
            bars = await self._guarded(errors, sym, self.tiingo.eod_prices(sym, start))
            if not bars:
                self._us_hist_failed[sym] = now
            elif sym in in_book:
                await self.store_us_eod(sym, bars, now)
            else:
                self._us_seed_bars[sym] = bars
        waiting = [s for s in missing if s not in in_book and s not in self._us_seed_bars and not failed_recently(s)]
        if self._us_seed_bars and not waiting:
            for sym, bars in list(self._us_seed_bars.items()):
                await self.store_us_eod(sym, bars, now)
            self._us_seed_bars.clear()

    async def _ensure_us_instruments(self, tickers: dict[str, str], now: float, errors: list[str]) -> None:
        async with self.sf() as s:
            # a row without a name came from the universe's daily history: add the name once it is in a book
            have = set(
                (await s.execute(select(Instrument.symbol).where(Instrument.symbol.in_(list(tickers.values())),
                                                                 Instrument.name.is_not(None))))
                .scalars()
            )
        for ticker, sym in tickers.items():
            if sym in have or now - self._us_meta_failed.get(sym, -META_RETRY_S) < META_RETRY_S:
                continue
            assert self.tiingo is not None
            try:
                meta = await self.tiingo.metadata(ticker)
            except TiingoBudgetExhausted:
                raise
            except TiingoError as e:
                self._us_meta_failed[sym] = now
                errors.append(f"{sym}: {self._redact(str(e))}")
                continue
            if meta is None or not meta.name:
                self._us_meta_failed[sym] = now  # also stops a nameless answer being asked for every step
            if meta is None:
                continue
            async with self.sf() as s:
                inst = await s.get(Instrument, sym)
                if inst is not None:
                    merged = dict(inst.liquidity or {})
                    if meta.exchange:
                        merged["exchange"] = meta.exchange
                    inst.name, inst.liquidity, inst.updated_at = meta.name, merged, now
                    await s.commit()
                    continue
                await insert_ignore(
                    s,
                    Instrument,
                    {
                        "symbol": sym, "market": "us", "currency": "USD", "name": meta.name,
                        "source_id": ticker, "isin": None, "lot_size": 0.0, "active": True,
                        "liquidity": {"exchange": meta.exchange} if meta.exchange else None,
                        "updated_at": now,
                    },
                    ["symbol"],
                )
                await s.commit()

    async def _us_quotes(self, tickers: dict[str, str], now: float) -> int:
        assert self.tiingo is not None
        quotes = await self.tiingo.iex_quotes(list(tickers))
        rows: dict[str, dict[str, Any]] = {}
        for q in quotes:
            sym = tickers.get(q.ticker)
            if sym is None:
                continue
            two_sided = q.bid is not None and q.ask is not None and q.bid > 0 and q.ask >= q.bid
            if two_sided and q.quote_ts is not None:
                assert q.bid is not None and q.ask is not None
                last = q.last if q.last is not None and q.last > 0 else (q.bid + q.ask) / 2
                ts: float = q.quote_ts
                row: dict[str, Any] = {"kind": "iex_quote", "bid": q.bid, "ask": q.ask, "last": last}
            elif q.last is not None and q.last > 0 and q.last_ts is not None:
                ts = q.last_ts
                row = {"kind": "iex_last", "bid": None, "ask": None, "last": q.last}
            else:
                continue  # no usable price or no venue timestamp: store nothing rather than guess
            row.update(symbol=sym, ts=ts, received_at=now, session_date=session_date("us", ts),
                       source="tiingo_iex")
            rows[sym] = row
        if not rows:
            return 0
        async with self.sf() as s:
            existing = dict(
                (await s.execute(select(Quote.symbol, Quote.ts).where(Quote.symbol.in_(list(rows))))).all()
            )
            fresh = [r for sym, r in rows.items() if sym not in existing or existing[sym] <= r["ts"]]
            await upsert(
                s, Quote, fresh, ["symbol"],
                ["ts", "received_at", "kind", "bid", "ask", "last", "session_date", "source"],
            )
            await s.commit()
        return len(fresh)

    async def _us_bars(self, sym: str, today: date, now: float) -> int:
        assert self.tiingo is not None
        async with self.sf() as s:
            stored = (await s.execute(select(func.count()).select_from(Candle).where(
                Candle.symbol == sym, Candle.interval_min == 60))).scalar() or 0
        # The desk screens a symbol only with >= 60 closed hourly candles (~7 per US session): a symbol
        # new to a trading book gets a month at once (same single request) instead of waiting ~2 weeks.
        days = BAR_LOOKBACK_DAYS if stored >= BAR_BACKFILL_MIN else BAR_BACKFILL_DAYS
        start = (today - timedelta(days=days)).isoformat()
        bars = await self.tiingo.iex_bars(sym, start, "1hour")
        closed = [b for b in bars if b.ts + 3600 <= now]
        rows = [
            {"symbol": sym, "interval_min": 60, "ts": b.ts, "open": b.open, "high": b.high,
             "low": b.low, "close": b.close, "volume": b.volume}
            for b in closed
        ]
        async with self.sf() as s:
            await upsert(s, Candle, rows, ["symbol", "interval_min", "ts"],
                         ["open", "high", "low", "close", "volume"])
            await s.commit()
        return len(rows)

    async def _us_eod_fetch(self, sym: str, today: date, now: float) -> bool:
        """Fetch EOD history; store adjusted daily candles, liquidity and corporate actions.
        Returns True when the bar for `today` was present."""
        assert self.tiingo is not None
        start = (today - timedelta(days=EOD_LOOKBACK_DAYS)).isoformat()
        bars = await self.tiingo.eod_prices(sym, start)
        if not bars:
            return False
        await self.store_us_eod(sym, bars, now)
        return bars[-1].date == today.isoformat()

    async def store_us_eod(self, sym: str, bars: list[EodBar], now: float) -> None:
        candles = [
            {"symbol": sym, "interval_min": 1440,
             "ts": datetime.combine(date.fromisoformat(b.date), US_OPEN, NY).timestamp(),
             "open": b.adj_open, "high": b.adj_high, "low": b.adj_low, "close": b.adj_close,
             "volume": b.adj_volume}
            for b in bars
        ]
        recent = bars[-LIQUIDITY_SESSIONS:]
        liquidity = {
            "daily_value": sum(b.close * b.volume for b in recent) / len(recent),
            "price": bars[-1].close,
            "as_of": bars[-1].date,
            "sessions": len(recent),
        }
        new_actions: list[dict[str, Any]] = []
        async with self.sf() as s:
            for chunk in _chunks(candles):
                await upsert(s, Candle, chunk, ["symbol", "interval_min", "ts"],
                             ["open", "high", "low", "close", "volume"])
            inst = await s.get(Instrument, sym)
            if inst is None:
                s.add(Instrument(symbol=sym, market="us", currency="USD", name=None,
                                 source_id=to_ticker(sym), isin=None, lot_size=0.0, active=True,
                                 liquidity=liquidity, updated_at=now))
            else:
                merged = dict(inst.liquidity or {})
                merged.update(liquidity)
                inst.liquidity = merged
                inst.updated_at = now
            for b in bars:
                actions = []
                if abs(b.split_factor - 1.0) > 1e-9:
                    actions.append(("split", b.split_factor, "USD"))
                if b.div_cash > 0:
                    actions.append(("dividend", b.div_cash, "USD"))
                for kind, value, ccy in actions:
                    row = {"symbol": sym, "ex_date": b.date, "kind": kind, "value": value,
                           "currency": ccy, "source": "tiingo_eod", "detail": None, "detected_at": now}
                    if await insert_ignore(s, CorporateAction, row, ["symbol", "ex_date", "kind"]):
                        new_actions.append(row)
            await s.commit()
        for a in new_actions:
            if a["kind"] == "split":
                await report_incident(
                    self.sf, SERVICE, "info", "corporate_action",
                    f"{sym}: split {a['value']:g} on {a['ex_date']} (Tiingo EOD)", dict(a),
                )

    # ------------------------------------------------------------------ India (NSE)

    async def _nse_has_history(self) -> bool:
        async with self.sf() as s:
            return (
                await s.execute(
                    select(Candle.ts).where(Candle.interval_min == 1440, Candle.symbol.like("NSE:%")).limit(1)
                )
            ).first() is not None

    async def _nse_stored(self, d: date) -> bool:
        ts = session_epoch(d.isoformat(), SESSION_OPEN)
        async with self.sf() as s:
            return (
                await s.execute(
                    select(Candle.ts).where(Candle.interval_min == 1440, Candle.symbol.like("NSE:%"),
                                            Candle.ts == ts).limit(1)
                )
            ).first() is not None

    async def _step_in(self, now: float) -> None:
        st = self.status["in"]
        if not self.mk.in_enabled:
            st.set("disabled", "markets.in_enabled is false")
            return
        if now < self._in_next_try:
            return
        local = datetime.fromtimestamp(now, IST)
        today = local.date()
        ready_today = local.weekday() < 5 and local.hour >= self.mk.in_fetch_hour_ist
        try:
            if not await self._nse_has_history():
                start = today if ready_today else today - timedelta(days=1)
                n = await self.nse_backfill(start, now)
                if n == 0:
                    self._in_next_try = now + NSE_RETRY_S
                    st.set("degraded", "no bhavcopy found while backfilling")
                    return
                if ready_today and await self._nse_stored(today):
                    self._in_done = today.isoformat()
                st.set("ok", f"backfilled {n} sessions")
                st.last_success = now
                return
            if not ready_today or self._in_done == today.isoformat():
                if st.status == "starting":
                    st.set("ok", "waiting for the next bhavcopy")
                return
            rows = await self.nse.bhavcopy(today)
            if rows:
                res = await self.process_bhavcopy(rows, now)
                st.symbols = res["rows"]
                self._in_done = today.isoformat()
                st.set("ok")
            else:
                # Not published yet, or a holiday: store any recent missed sessions, retry in an hour.
                await self.nse_fill_recent(today, now)
                self._in_next_try = now + NSE_RETRY_S
                st.set("ok", f"bhavcopy for {today.isoformat()} not available yet")
            st.last_success = now
        except Exception as e:
            self._in_next_try = now + NSE_ERROR_RETRY_S
            msg = f"{type(e).__name__}: {e}"
            st.set("degraded", msg)
            await report_incident(self.sf, SERVICE, "warning", "nse_feed_error", msg)

    async def nse_fill_recent(self, today: date, now: float) -> int:
        """Walk back up to NSE_WALKBACK_DAYS before `today`, fetching sessions not yet stored and
        stopping at the first one already stored. Returns sessions processed."""
        found: list[list[BhavRow]] = []
        for k in range(1, NSE_WALKBACK_DAYS + 1):
            d = today - timedelta(days=k)
            if d.weekday() >= 5:
                continue
            if await self._nse_stored(d):
                break
            await self._sleep(self.nse_request_gap_s)
            rows = await self.nse.bhavcopy(d)
            if rows:
                found.append(rows)
        for rows in reversed(found):
            await self.process_bhavcopy(rows, now)
        return len(found)

    async def nse_backfill(self, start: date, now: float) -> int:
        """Fetch up to `nse_backfill_sessions` sessions walking back from `start` (404 days are
        holidays), at least `nse_request_gap_s` apart, then process them oldest first."""
        found: list[list[BhavRow]] = []
        d = start
        attempts = 0
        max_attempts = int(self.nse_backfill_sessions * 1.6) + 10
        while len(found) < self.nse_backfill_sessions and attempts < max_attempts:
            if d.weekday() < 5:
                if attempts:
                    await self._sleep(self.nse_request_gap_s)
                attempts += 1
                rows = await self.nse.bhavcopy(d)
                if rows:
                    found.append(rows)
            d -= timedelta(days=1)
        for rows in reversed(found):
            await self.process_bhavcopy(rows, now)
        return len(found)

    async def process_bhavcopy(self, rows: list[BhavRow], now: float) -> dict[str, int]:
        """Store one session's EQ rows. Idempotent: re-processing the same file changes nothing."""
        days = {r.trade_date for r in rows}
        if len(days) != 1:
            raise ValueError(f"bhavcopy mixes trade dates: {sorted(days)[:3]}")
        day = days.pop()
        open_ts = session_epoch(day, SESSION_OPEN)
        close_ts = session_epoch(day, SESSION_CLOSE)
        by_sym = {"NSE:" + r.symbol: r for r in rows}
        new_actions: list[dict[str, Any]] = []
        async with self.sf() as s:
            sub = (
                select(Candle.symbol, func.max(Candle.ts).label("mts"))
                .where(Candle.interval_min == 1440, Candle.symbol.like("NSE:%"), Candle.ts < open_ts,
                       Candle.ts >= open_ts - NSE_PREV_MAX_AGE_S)
                .group_by(Candle.symbol)
                .subquery()
            )
            prev_close = dict(
                (
                    await s.execute(
                        select(Candle.symbol, Candle.close).join(
                            sub, and_(Candle.symbol == sub.c.symbol, Candle.ts == sub.c.mts)
                        ).where(Candle.interval_min == 1440)
                    )
                ).all()
            )
            quote_ts = dict(
                (await s.execute(select(Quote.symbol, Quote.ts).where(Quote.symbol.like("NSE:%")))).all()
            )
            inst_asof: dict[str, str | None] = {}
            for sym, liq in (
                await s.execute(select(Instrument.symbol, Instrument.liquidity).where(Instrument.market == "in"))
            ):
                inst_asof[sym] = liq.get("as_of") if isinstance(liq, dict) else None

            candles, instruments, quotes = [], [], []
            candidates: list[dict[str, Any]] = []
            comparable = 0
            gap_note = ""
            for sym, r in by_sym.items():
                candles.append({"symbol": sym, "interval_min": 1440, "ts": open_ts, "open": r.open,
                                "high": r.high, "low": r.low, "close": r.close, "volume": r.volume})
                asof = inst_asof.get(sym, "")
                if sym not in inst_asof or asof is None or str(asof) < day:
                    instruments.append({
                        "symbol": sym, "market": "in", "currency": "INR", "name": r.name,
                        "source_id": r.symbol, "isin": r.isin, "lot_size": r.lot_size, "active": True,
                        "liquidity": {"daily_value": r.turnover, "price": r.close, "as_of": day},
                        "updated_at": now,
                    })
                if sym not in quote_ts or quote_ts[sym] < close_ts:
                    quotes.append({"symbol": sym, "ts": close_ts, "received_at": now, "kind": "official_close",
                                   "bid": None, "ask": None, "last": r.close, "session_date": day,
                                   "source": "nse_bhavcopy"})
                stored = prev_close.get(sym)
                if stored and r.prev_close:
                    comparable += 1
                if stored and r.prev_close and abs(stored - r.prev_close) / stored > PREV_CLOSE_TOLERANCE:
                    ratio = stored / r.prev_close
                    match = match_split_ratio(ratio)
                    candidates.append({
                        "symbol": sym, "ex_date": day, "kind": "split" if match else "suspect",
                        "value": match if match else ratio, "currency": "INR", "source": "nse_bhavcopy",
                        "detail": {"stored_prev_close": stored, "nse_prev_close": r.prev_close,
                                   "ratio": round(ratio, 6),
                                   "note": "NSE previous close differs from the close we stored"},
                        "detected_at": now,
                    })
            # A real corporate action touches a handful of symbols. If a large share of the file disagrees
            # with our stored closes, a session is missing from OUR history (e.g. a skipped file), so the
            # comparison is meaningless: infer nothing, report the gap once.
            systemic = len(candidates) > max(SYSTEMIC_MIN, SYSTEMIC_SHARE * max(comparable, 1))
            if systemic:
                gap_note = (f"{len(candidates)} of {comparable} NSE symbols disagree with our stored previous close "
                            f"on {day}: a session is missing from local history; no corporate actions inferred")
            else:
                for action in candidates:
                    if await insert_ignore(s, CorporateAction, action, ["symbol", "ex_date", "kind"]):
                        new_actions.append(action)
            for chunk in _chunks(candles):
                await upsert(s, Candle, chunk, ["symbol", "interval_min", "ts"],
                             ["open", "high", "low", "close", "volume"])
            for chunk in _chunks(instruments):
                await upsert(s, Instrument, chunk, ["symbol"],
                             ["market", "currency", "name", "source_id", "isin", "lot_size", "active",
                              "liquidity", "updated_at"])
            for chunk in _chunks(quotes):
                await upsert(s, Quote, chunk, ["symbol"],
                             ["ts", "received_at", "kind", "bid", "ask", "last", "session_date", "source"])
            await s.commit()
        if gap_note:
            await report_incident(self.sf, SERVICE, "warning", "nse_history_gap", gap_note)
        for a in new_actions:
            if a["kind"] == "split":
                msg = f"{a['symbol']}: likely split/bonus {a['value']:g} effective {day} (prev-close check)"
            else:
                msg = (f"{a['symbol']}: NSE previous close {a['detail']['nse_prev_close']} differs from stored "
                       f"{a['detail']['stored_prev_close']} on {day}; unexplained corporate action?")
            await report_incident(self.sf, SERVICE, "warning", "corporate_action", msg, a["detail"])
        return {"rows": len(by_sym), "actions": len(new_actions)}

    # ------------------------------------------------------------------ FX

    async def _step_fx(self, now: float) -> None:
        st = self.status["fx"]
        if not self.mk.fx_enabled:
            st.set("disabled", "markets.fx_enabled is false")
            return
        day = datetime.fromtimestamp(now, IST).date().isoformat()
        if self._fx_done == day or now < self._fx_next_try:
            return
        try:
            q = await self.fx.rate("USD", "INR")
            async with self.sf() as s:
                await upsert(
                    s, FxRate,
                    [{"pair": q.pair, "date": q.date, "rate": q.rate, "source": FX_SOURCE, "fetched_at": now}],
                    ["pair", "date"], ["rate", "source", "fetched_at"],
                )
                await s.commit()
        except Exception as e:
            self._fx_next_try = now + FX_ERROR_RETRY_S
            msg = f"{type(e).__name__}: {e}"
            st.set("degraded", msg)
            await report_incident(self.sf, SERVICE, "warning", "fx_feed_error", msg)
            return
        self._fx_done = day
        st.symbols = 1
        st.set("ok", f"USDINR {q.rate} for {q.date}")
        st.last_success = now


def _shared_budget(settings: Any) -> Any:
    """File-backed Tiingo budget next to the SQLite database (or ./data), shared across restarts."""
    from pathlib import Path

    from trading_ai.marketdata.tiingo import FileTiingoBudget

    url = str(getattr(settings, "database_url", ""))
    base = Path(url.split("///", 1)[1]).parent if url.startswith("sqlite") and "///" in url else Path("data")
    return FileTiingoBudget(str(base / "tiingo_budget.db"))

"""The shadow pipeline as a supervised process. SHADOW ONLY. Disabled by default (config pipeline.enabled).

What it may touch:
  * pipeline.db (its own file): candidates, plans, verdicts, journal, news, state, heartbeat.
  * trading_ai.db, READ-ONLY. Each cycle reconciles the ledger rows added since the last cycle (live_source.py).
  * Kraken public endpoints through the PIPELINE budget file (separate from the live-feed budget).
  * GDELT through the shared GDELT limiter.
What it may not touch: the live database for writing, the live risk limits, orders, exits, the live-feed budget.

Request use per cycle (measured in the live scan, see STAGE3_DESIGN.md R6):
  * ticker batches for every USD market: ceil(markets / 20) requests (34 for 664 markets);
  * OHLC + depth for the active tier only, capped at max_scan_symbols (2 requests each).
Failure handling: exceptions are journaled with backoff. A live-schema change or an unreconciled live fill stops the
pipeline. The supervisor restarts this process alone and never pauses live trading because of it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from trading_ai.core.config import PipelineConfig
from trading_ai.core.memory import free_memory_mb
from trading_ai.marketdata import discovery
from trading_ai.marketdata.kraken import KrakenPublicClient, MarketDataError, TickerStats
from trading_ai.marketdata.request_budget import CORE, PIPELINE_POLICY, SCAN
from trading_ai.pipeline import fees, learning_job, panel, runner
from trading_ai.pipeline.live_source import (
    LiveDatabaseChanged,
    LiveSnapshot,
    live_sqlite_path,
    reconcile,
    snapshot,
)
from trading_ai.pipeline.shadow_limits import ShadowLimits, load_shadow_limits
from trading_ai.pipeline.universe import MIN_HISTORY_BARS, Member, assign_tiers
from trading_ai.store.guard import open_agent_connection, open_pipeline_connection
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up
from trading_ai.strategies.base import Candles

log = logging.getLogger(__name__)
SECONDS_PER_DAY = 86400
CORE_ALTNAMES = {"XBTUSD": "BTC/USD", "ETHUSD": "ETH/USD"}  # Kraken altname -> symbol used across the system
PAUSED_MEMORY = "paused_memory"
META_REFRESH_S = SECONDS_PER_DAY  # AssetPairs metadata changes rarely
# Liveness for the supervisor (heartbeat timeout 180 s). A cycle takes about 7 minutes and cycles are 20 minutes
# apart, so the end-of-cycle heartbeat alone looked stale and the supervisor killed the pipeline (2026-11-09).
KEEPALIVE_S = 30.0
CYCLE_TIMEOUT_S = 900.0  # measured cycles took 413-445 s; a hung cycle becomes a journaled cycle_error, not a hang

Notify = Callable[[str], Awaitable[object]]


def display_symbol(altname: str) -> str:
    """Kraken's XBT is BTC everywhere else in this system."""
    if altname in CORE_ALTNAMES:
        return CORE_ALTNAMES[altname]
    if altname.startswith("XBT"):
        return "BTC" + altname[3:]
    return altname


@dataclass(frozen=True)
class CycleReport:
    status: str  # "ran" or "paused_memory"
    outcomes: dict[str, int]
    requests: int = 0
    detail: str = ""


class _Dict:
    """Synchronous source over data already fetched for this cycle."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def candles(self, symbol: str) -> Candles | None:
        return self._data.get(symbol)

    def book(self, symbol: str) -> Any:
        return self._data.get(symbol)


class PipelineService:
    def __init__(
        self,
        *,
        cfg: PipelineConfig,
        pipeline_db: str,
        live_db_url: str,
        kraken_budget_db: str,
        limits_path: str,
        discovery_cfg: discovery.DiscoveryConfig,
        taker_fee: float,
        reviewer: runner.Reviewer | None = None,
        llm: Any | None = None,
        ai_budget: Any | None = None,
        alpha_key: str | None = None,
        newsdata_key: str | None = None,
        client: Any | None = None,
        news_http: httpx.AsyncClient | None = None,
        notify: Notify | None = None,
        memory_fn: Callable[[], float | None] = free_memory_mb,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.pipeline_db = pipeline_db
        self.live_path = str(live_sqlite_path(live_db_url))
        self.limits: ShadowLimits = load_shadow_limits(limits_path)
        self.discovery_cfg = discovery_cfg
        self.taker_fee = taker_fee
        self.reviewer = reviewer
        self.llm = llm
        self.ai_budget = ai_budget  # llm/budget_store.SharedBudget for the pipeline's own daily AI ceilings
        self._keys = tuple(k for k in (alpha_key, newsdata_key) if k)
        self._alpha_key = alpha_key
        self._newsdata_key = newsdata_key
        self.notify = notify
        self.memory_fn = memory_fn
        self.now = now
        self.news_http = news_http or httpx.AsyncClient(timeout=15)
        # Everything the pipeline reads from Kraken uses the PIPELINE budget file, never the live-feed budget.
        self.client = client or KrakenPublicClient(budget_path=kraken_budget_db, priority=SCAN, policy=PIPELINE_POLICY)
        self.core_client = client or KrakenPublicClient(budget_path=kraken_budget_db, priority=CORE,
                                                        policy=PIPELINE_POLICY)
        self._meta: dict[str, dict[str, Any]] = {}  # AssetPairs metadata, refreshed daily
        self._meta_at = 0.0
        self._pending_weekly: str | None = None
        self._requests = 0
        Path(pipeline_db).parent.mkdir(parents=True, exist_ok=True)
        plain = sqlite3.connect(pipeline_db)
        migrate_up(plain, PIPELINE_MIGRATIONS)  # our own file only; the live database is never migrated
        plain.close()

    # ----- state, journal, heartbeat (pipeline.db only) ----------------------------------------------------

    def _state_get(self, conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM pipeline_state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else None

    def _state_set(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO pipeline_state (key, value, updated) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated = excluded.updated",
            (key, value, self.now()),
        )

    def _journal(self, conn: sqlite3.Connection, ts: float, symbol: str, outcome: str, payload: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (?, ?, ?, ?)",
            (ts, symbol, outcome, json.dumps(payload, allow_nan=False, sort_keys=True, default=str)),
        )

    def heartbeat(self, status: str, info: dict[str, Any] | None = None) -> None:
        conn = open_pipeline_connection(self.pipeline_db)
        try:
            conn.execute(
                "UPDATE pipeline_heartbeat SET ts = ?, pid = ?, status = ?, info = ? WHERE id = 1",
                (self.now(), os.getpid(), status, json.dumps(info or {}, default=str)),
            )
        finally:
            conn.close()

    def touch(self) -> None:
        """Liveness only: refresh the heartbeat time and pid, keeping the last cycle's status and info."""
        conn = open_pipeline_connection(self.pipeline_db)
        try:
            conn.execute("UPDATE pipeline_heartbeat SET ts = ?, pid = ? WHERE id = 1", (self.now(), os.getpid()))
        finally:
            conn.close()

    async def _keepalive(self) -> None:
        while True:
            try:
                self.touch()
            except Exception as exc:  # a missed touch is retried; the supervisor tolerates several
                log.warning("pipeline keepalive failed (%s)", type(exc).__name__)
            await asyncio.sleep(KEEPALIVE_S)

    # ----- universe and market data ------------------------------------------------------------------------

    async def _refresh_meta(self) -> None:
        pairs = await self.client.asset_pairs()
        quote = self.discovery_cfg.quote.upper()
        self._meta = {n: m for n, m in pairs.items() if str(m.get("quote", "")).endswith(quote)}
        self._meta_at = self.now()
        self._requests += 1

    async def _scan_tickers(self) -> list[discovery.PairReport]:
        altnames = [str(m.get("altname", n)) for n, m in self._meta.items()]
        stats: dict[str, TickerStats] = await self.client.ticker_stats(altnames)  # batched by the client
        self._requests += (len(altnames) + 19) // 20
        reports = []
        for name, meta in self._meta.items():
            alt = str(meta.get("altname", name))
            reports.append(discovery.evaluate_pair(name, meta, stats.get(alt) or stats.get(name), self.discovery_cfg))
        reports.sort(key=lambda r: (not r.eligible, -(r.quote_volume_24h or 0.0)))
        return reports

    def _open_positions(self) -> frozenset[str]:
        live = open_agent_connection(self.live_path)
        try:
            rows = live.execute("SELECT symbol FROM positions WHERE qty > 0").fetchall()
        finally:
            live.close()
        return frozenset(str(r[0]) for r in rows)  # live symbols are display names, e.g. "BTC/USD"

    async def _fetch_market(self, altname: str, core: bool) -> tuple[Candles | None, Any]:
        client = self.core_client if core else self.client
        candles = book = None
        try:
            rows = await client.ohlc(altname, self.cfg.candle_interval_min)
            self._requests += 1
            if rows:
                candles = Candles(
                    np.array([r.ts for r in rows]), np.array([r.open for r in rows]),
                    np.array([r.high for r in rows]), np.array([r.low for r in rows]),
                    np.array([r.close for r in rows]), np.array([r.volume for r in rows]),
                )
        except MarketDataError as exc:
            log.info("ohlc unavailable for %s: %s", altname, exc)
        try:
            book = await client.depth(altname, 25)
            self._requests += 1
        except MarketDataError as exc:
            log.info("depth unavailable for %s: %s", altname, exc)
        return candles, book

    # ----- one cycle ---------------------------------------------------------------------------------------

    async def run_once(self) -> CycleReport:
        now = self.now()
        self._requests = 0
        conn = open_pipeline_connection(self.pipeline_db)
        try:
            free = self.memory_fn()
            if free is not None and free < self.cfg.memory_floor_mb:
                self._journal(conn, now, "*", "memory_guard", {"free_mb": round(free, 1),
                                                               "floor_mb": self.cfg.memory_floor_mb})
                self.heartbeat("paused_memory", {"free_mb": round(free, 1)})
                return CycleReport("paused_memory", {}, detail=f"free {free:.0f} MB below floor")

            # Ledger check: the first run records a baseline; later runs reconcile what was added since the last cycle.
            stored = self._state_get(conn, "live_baseline")
            baseline = LiveSnapshot.from_json(stored) if stored else snapshot(self.live_path)
            recon = reconcile(self.live_path, baseline)  # raises LiveDatabaseChanged: the cycle stops here
            self._state_set(conn, "live_baseline", snapshot(self.live_path).to_json())
            self._journal(conn, now, "*", "live_reconciled", {
                "new_fills": recon.new_fills, "new_decisions": recon.new_decisions,
                "limits_hashes": list(recon.limits_hashes)})

            if not self._meta or now - self._meta_at > META_REFRESH_S:
                await self._refresh_meta()
            reports = await self._scan_tickers()
            eligible = [r for r in reports if r.eligible]
            excl = discovery.exclusion_counts(reports)
            self._state_set(conn, "coverage", json.dumps(
                {"markets": len(reports), "eligible": len(eligible), "exclusions": excl}, sort_keys=True))

            held = self._open_positions()
            open_pairs = frozenset(r.pair for r in reports if display_symbol(r.altname) in held)
            members = assign_tiers(reports, open_pairs=open_pairs)
            # OHLC and depth only for the active tier: BTC and ETH always, then the top eligible up to the cap.
            core = [m for m in members if m.eligible and display_symbol(m.altname) in CORE_ALTNAMES.values()]
            active = [m for m in members if m.tier == "A" and m not in core]
            selected = (core + active)[: max(self.cfg.max_scan_symbols, len(core))]

            prices: dict[str, float] = {}
            candles: dict[str, Candles | None] = {}
            books: dict[str, Any] = {}
            run_members: list[Member] = []
            for m in selected:
                sym = display_symbol(m.altname)
                c, book = await self._fetch_market(m.altname, core=sym in CORE_ALTNAMES.values())
                candles[sym], books[sym] = c, book
                if c is not None:
                    prices[sym] = float(c.close[-1])
                run_members.append(replace(m, pair=sym, shadow_only=(c is None or len(c) < MIN_HISTORY_BARS)))

            # Taker fee from the tier that the simulated 30-day volume reaches (read-only from the live fills table).
            live = open_agent_connection(self.live_path)
            try:
                volume = fees.simulated_30d_volume_usd(live, now)
            finally:
                live.close()
            tier = fees.load_schedule().tier_for(volume)
            self._journal(conn, now, "*", "fee_tier", {"tier": tier.name, "taker": tier.taker,
                                                       "volume_30d_usd": round(volume, 2),
                                                       "schedule_date": fees.load_schedule().schedule_date,
                                                       "source": tier.source})

            alt_ok = await self._fetch_alt_news(conn, now)
            outcomes = await runner.cycle(
                conn,
                mode="shadow",
                live_db_path=self.live_path,
                members=run_members,
                candles=_Dict(candles),
                books=_Dict(books),
                news_http=self.news_http,
                prices=prices,
                caps=self.limits.caps,
                allowed_symbols=self.limits.allowed_symbols,
                taker_fee=tier.taker,
                reviewer=self.reviewer,
                llm=self.llm,
                ai_gate=self._ai_gate if self.ai_budget is not None else None,
                gdelt_enabled=self.cfg.gdelt_enabled,
                alt_news_ok=alt_ok,
                now=self.now,
            )
            self._journal(conn, self.now(), "*", "coverage_cycle", {
                "markets": len(reports), "eligible": len(eligible), "ohlc_depth_fetched": len(selected),
                "eligible_not_fetched": len(eligible) - len(selected), "requests": self._requests,
                "exclusions": excl})
            if self.cfg.learning_enabled:
                result = learning_job.run(conn, enabled=True, now=self.now())
                self._journal(conn, self.now(), "*", f"learning_{result.status}", {"reason": result.reason})
            self._maybe_weekly(conn)
            self.heartbeat("ok", {"outcomes": outcomes.outcomes, "symbols": len(run_members),
                                  "requests": self._requests, "limits_sha256": self.limits.digest[:16]})
            return CycleReport("ran", outcomes.outcomes, requests=self._requests)
        finally:
            conn.close()

    def alpha_interval_s(self) -> float:
        """Broad Alpha Vantage queries are spread evenly over the free daily allowance minus the candidate reserve."""
        from trading_ai.pipeline import news_sources

        broad_per_day = max(1, news_sources.ALPHA_DAILY_CAP - self.cfg.alpha_candidate_reserve)
        return SECONDS_PER_DAY / broad_per_day

    def _ai_gate(self, kind: str) -> bool:
        """One pipeline AI call of this kind may go ahead today. Counted per UTC day in the shared budget file,
        separately from (and in addition to) the provider-wide caps that LLMClient enforces on every attempt."""
        cap = {"review": self.cfg.groq_reviews_per_day, "triage": self.cfg.groq_triage_per_day}[kind]
        if self.ai_budget is None:
            return True  # not wired (tests, rules-only); the provider-wide caps in LLMClient still apply
        return bool(self.ai_budget.reserve(f"pipeline-groq-{kind}", 0, 1 << 62, cap))

    async def _fetch_alt_news(self, conn: sqlite3.Connection, now: float) -> bool:
        """Fetch due sources and return whether FRESH news is available.

        Fresh news is available only if the fresh-capable source (Alpha Vantage) succeeded within two scheduled
        intervals. NewsData.io is always delayed, so its success never makes fresh news available. Failures are
        journaled as unavailable, with every key redacted from the reason."""
        from trading_ai.pipeline import news_sources

        interval = self.alpha_interval_s()
        for name, key in (("alphavantage", self._alpha_key), ("newsdata", self._newsdata_key)):
            if not key:
                continue
            if name == "alphavantage":
                last_attempt = float(self._state_get(conn, "alpha_last_attempt") or 0.0)
                if now - last_attempt < interval:
                    continue  # not due yet: keeps the free quota spread over the whole day
                self._state_set(conn, "alpha_last_attempt", str(now))
            try:
                if name == "alphavantage":
                    items = await news_sources.fetch_alpha(
                        self.news_http, conn, key, now,
                        ("CRYPTO:BTC", "CRYPTO:ETH", "CRYPTO:SOL", "CRYPTO:XRP"),
                        reserve=self.cfg.alpha_candidate_reserve)
                else:
                    items = await news_sources.fetch_newsdata(self.news_http, conn, key, now)
                news_sources.store(conn, items, now)
                if name == "alphavantage":
                    self._state_set(conn, "alpha_last_ok", str(now))
                self._journal(conn, now, "*", "news_source_ok", {"source": name, "articles": len(items)})
            except news_sources.NewsSourceError as exc:
                reason = news_sources.redact(str(exc), self._keys)[:200]
                self._journal(conn, now, "*", "news_source_unavailable", {"source": name, "reason": reason})
            except Exception as exc:  # a news source must never stop the cycle; the type name carries no key
                self._journal(conn, now, "*", "news_source_unavailable",
                              {"source": name, "reason": f"unexpected {type(exc).__name__}"})
        last_ok = float(self._state_get(conn, "alpha_last_ok") or 0.0)
        return last_ok > 0 and now - last_ok <= 2 * interval

    def _maybe_weekly(self, conn: sqlite3.Connection) -> None:
        last = float(self._state_get(conn, "weekly_summary_at") or 0.0)
        if self.notify is None or self.now() - last < self.cfg.weekly_summary_days * SECONDS_PER_DAY:
            return
        self._pending_weekly = panel.weekly_text(self.pipeline_db, self.now())

    async def _send_pending_weekly(self) -> None:
        if not self._pending_weekly or self.notify is None:
            return
        text, self._pending_weekly = self._pending_weekly, None
        await self.notify(text)  # only a delivered summary moves the weekly timestamp
        conn = open_pipeline_connection(self.pipeline_db)
        try:
            self._state_set(conn, "weekly_summary_at", str(self.now()))
        finally:
            conn.close()

    async def run_forever(self) -> None:
        keepalive = asyncio.create_task(self._keepalive())
        try:
            await self._loop()
        finally:
            keepalive.cancel()

    async def _loop(self) -> None:
        backoff = 0.0
        while True:
            try:
                report = await asyncio.wait_for(self.run_once(), CYCLE_TIMEOUT_S)
                await self._send_pending_weekly()
                backoff = 0.0
                log.info("pipeline cycle %s requests=%s %s", report.status, report.requests, report.outcomes)
            except LiveDatabaseChanged as exc:
                conn = open_pipeline_connection(self.pipeline_db)
                try:
                    self._journal(conn, self.now(), "*", "live_integrity_stop", {"reason": str(exc)[:300]})
                finally:
                    conn.close()
                self.heartbeat("stopped_live_change", {"reason": str(exc)[:200]})
                raise  # never retried silently
            except Exception as exc:  # isolated: journaled, then retried after backoff
                backoff = min(900.0, max(30.0, backoff * 2))
                conn = open_pipeline_connection(self.pipeline_db)
                try:
                    self._journal(conn, self.now(), "*", "cycle_error",
                                  {"error": type(exc).__name__, "backoff_s": backoff})
                finally:
                    conn.close()
                self.heartbeat("error", {"error": type(exc).__name__})
                log.warning("pipeline cycle failed (%s); retry in %.0fs", type(exc).__name__, backoff)
                await asyncio.sleep(backoff)
                continue
            await asyncio.sleep(self.cfg.cycle_seconds)

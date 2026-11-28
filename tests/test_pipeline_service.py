"""Shadow pipeline service: request budgets, ledger reconciliation on the real schema, shadow limits, costs,
coverage, supervision, memory guard, weekly summary timing, and the shared LLM budget. All offline."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from trading_ai.core.config import PipelineConfig, load_app_config
from trading_ai.core.db import SessionFactory
from trading_ai.core.memory import free_memory_mb
from trading_ai.core.ops import TRADING_PAUSED, get_state
from trading_ai.llm.budget_store import SharedBudget, estimate_tokens
from trading_ai.marketdata import discovery
from trading_ai.marketdata import request_budget as rb
from trading_ai.marketdata.discovery import DiscoveryConfig
from trading_ai.marketdata.kraken import KrakenPublicClient, MarketDataError, TickerStats
from trading_ai.pipeline import costs, runner
from trading_ai.pipeline.live_source import (
    LiveDatabaseChanged,
    LiveSnapshot,
    live_sqlite_path,
    reconcile,
    snapshot,
)
from trading_ai.pipeline.service import PipelineService, display_symbol
from trading_ai.pipeline.shadow_limits import load_shadow_limits
from trading_ai.store.guard import open_agent_connection
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up
from trading_ai.strategies.base import Candles

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_800_000_000.0
TEST_POLICY = rb.BudgetPolicy(capacity=10.0, refill_per_s=0.5, scan_reserve=5.0)


# --- Kraken request budgets -------------------------------------------------------------------------------


def test_scan_cannot_take_the_reserve_that_core_feeds_need(tmp_path: Path) -> None:
    conn = rb.open_budget(str(tmp_path / "b.db"), TEST_POLICY)
    grants = [rb.acquire(conn, rb.SCAN, TEST_POLICY, now=lambda: T0) for _ in range(10)]
    assert sum(g.allowed for g in grants) == 5  # scan may spend only while more than the reserve remains
    assert rb.acquire(conn, rb.CORE, TEST_POLICY, now=lambda: T0).allowed is True
    conn.close()


def test_budget_refills_slowly_and_rejects_unknown_priority(tmp_path: Path) -> None:
    conn = rb.open_budget(str(tmp_path / "b.db"), TEST_POLICY)
    clock = [T0]
    for _ in range(10):
        rb.acquire(conn, rb.CORE, TEST_POLICY, now=lambda: clock[0])
    assert rb.acquire(conn, rb.CORE, TEST_POLICY, now=lambda: clock[0]).allowed is False
    clock[0] += 2
    assert rb.acquire(conn, rb.CORE, TEST_POLICY, now=lambda: clock[0]).allowed is True
    with pytest.raises(ValueError):
        rb.acquire(conn, "vip", TEST_POLICY, now=lambda: clock[0])
    conn.close()


def test_pipeline_daily_cap_stops_requests_for_the_rest_of_the_day(tmp_path: Path) -> None:
    capped = rb.BudgetPolicy(capacity=10.0, refill_per_s=100.0, scan_reserve=0.0, daily_cap=3)
    conn = rb.open_budget(str(tmp_path / "b.db"), capped)
    grants = [rb.acquire(conn, rb.CORE, capped, now=(lambda t=T0 + i: t)) for i in range(5)]
    assert [g.allowed for g in grants] == [True, True, True, False, False]
    assert grants[3].reason == "daily request cap reached"
    conn.close()


def test_pipeline_policy_is_conservative() -> None:
    assert rb.PIPELINE_POLICY.refill_per_s <= 0.25 and rb.PIPELINE_POLICY.daily_cap == 10_000
    assert rb.PIPELINE_POLICY.fail_open is False
    assert rb.LIVE_POLICY.fail_open is True and rb.LIVE_POLICY.daily_cap is None


async def test_pipeline_budget_failure_fails_closed(tmp_path: Path) -> None:
    broken = tmp_path / "not_a_db"
    broken.mkdir()  # a directory cannot be opened as a database file
    client = KrakenPublicClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
                                budget_path=str(broken), priority=rb.CORE, policy=rb.PIPELINE_POLICY)
    with pytest.raises(MarketDataError, match="budget storage"):
        await client._get("Ticker", {"pair": "XBTUSD"})
    await client.close()


async def test_live_feed_budget_failure_fails_open_and_the_request_proceeds(tmp_path: Path) -> None:
    broken = tmp_path / "not_a_db"
    broken.mkdir()
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"error": [], "result": {}})

    client = KrakenPublicClient(transport=httpx.MockTransport(handler), budget_path=str(broken),
                                priority=rb.CORE, policy=rb.LIVE_POLICY)
    await client._get("Ticker", {"pair": "XBTUSD"})  # must not stall or raise
    await client.close()
    assert len(sent) == 1


async def test_live_feed_without_budget_touches_no_budget_file(tmp_path: Path) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"error": [], "result": {}})

    client = KrakenPublicClient(transport=httpx.MockTransport(handler), priority=rb.CORE)
    await client._get("Ticker", {"pair": "XBTUSD"})
    await client.close()
    assert len(sent) == 1 and list(tmp_path.iterdir()) == []


async def test_scan_gives_up_when_the_budget_is_held_and_sends_nothing(tmp_path: Path) -> None:
    path = str(tmp_path / "b.db")
    conn = rb.open_budget(path, TEST_POLICY)
    for _ in range(6):
        rb.acquire(conn, rb.CORE, TEST_POLICY, now=lambda: T0)
    conn.close()
    sent: list[str] = []
    client = KrakenPublicClient(transport=httpx.MockTransport(
        lambda r: (sent.append(str(r.url)), httpx.Response(200, json={"error": [], "result": {}}))[1]),
        budget_path=path, priority=rb.SCAN, policy=TEST_POLICY)
    client.SCAN_ATTEMPTS = 1
    with pytest.raises(MarketDataError, match="kraken budget"):
        await client._get("Ticker", {"pair": "XBTUSD"})
    await client.close()
    assert sent == []


# --- shadow limits and costs ------------------------------------------------------------------------------


def test_shadow_limits_load_and_are_hashed() -> None:
    lim = load_shadow_limits(ROOT / "config" / "shadow_risk_limits.yaml")
    assert lim.allowed_symbols == () and lim.caps.max_gross == 0.5 and len(lim.digest) == 64


def test_shadow_limits_refuse_unknown_keys_and_loosened_ceilings(tmp_path: Path) -> None:
    base = (ROOT / "config" / "shadow_risk_limits.yaml").read_text(encoding="utf-8")
    bad = tmp_path / "a.yaml"
    bad.write_text(base + "max_leverage: 3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown shadow limit keys"):
        load_shadow_limits(bad)
    loose = tmp_path / "b.yaml"
    loose.write_text(base.replace("max_gross_exposure_pct: 0.50", "max_gross_exposure_pct: 0.90"), encoding="utf-8")
    with pytest.raises(ValueError):
        load_shadow_limits(loose)


def test_shadow_loader_never_reads_the_live_risk_file() -> None:
    source = (ROOT / "src" / "trading_ai" / "pipeline" / "shadow_limits.py").read_text(encoding="utf-8")
    assert "config/risk_limits.yaml" not in source and "risk_limits_path" not in source


def test_cost_is_fee_plus_spread_for_a_deep_tight_book() -> None:
    est = costs.estimate(entry=110.0, bids=[[109.99, 1e6]], asks=[[110.01, 1e6]], order_notional=1500,
                         taker_fee=0.008)
    assert not isinstance(est, str)
    assert est.fee_per_unit == pytest.approx(2 * 0.008 * 110.0)
    assert est.spread_per_unit == pytest.approx(0.02) and est.slippage_per_unit == pytest.approx(0.0)


def test_thin_book_is_refused_not_guessed() -> None:
    assert costs.estimate(entry=110, bids=[[109.9, 0.1]], asks=[[110.1, 0.1]], order_notional=1500,
                          taker_fee=0.008) == "insufficient depth for the order"
    assert costs.estimate(entry=110, bids=[], asks=[[110.1, 9]], order_notional=100, taker_fee=0.008) == "no order book"


def test_slippage_counts_when_the_order_walks_the_book() -> None:
    est = costs.estimate(entry=110.0, bids=[[109.99, 5], [109.0, 1000]], asks=[[110.01, 5], [112.0, 1000]],
                         order_notional=1100, taker_fee=0.0)
    assert not isinstance(est, str) and est.slippage_per_unit > 0


# --- live database: real schema, read-only, reconciled ----------------------------------------------------


def _live_db(tmp_path: Path) -> Path:
    from sqlalchemy import create_engine

    from trading_ai.core.models import Base

    path = tmp_path / "trading_ai.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO account (id, cash, starting_cash, peak_equity, day, day_start_equity, updated_at) "
                 "VALUES (1, 10000, 10000, 10000, '2026-11-09', 10000, 0)")
    conn.commit()
    conn.close()
    return path


def _live_write(path: Path, sql: str, args: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(path)
    conn.execute(sql, args)
    conn.commit()
    conn.close()


def _intent(path: Path, intent_id: int) -> None:
    _live_write(path, "INSERT INTO order_intents (id, created_at, symbol, target_weight, idempotency_key, status) "
                      "VALUES (?, ?, 'BTC/USD', 0.1, ?, 'processed')", (intent_id, T0, f"k{intent_id}"))


def _decision(path: Path, intent_id: int, outcome: str = "approved") -> None:
    _live_write(path, "INSERT INTO risk_decisions (ts, intent_id, symbol, outcome, requested_weight, approved_weight, "
                      "quantity, notional, reasons, limits_hash) VALUES (?, ?, 'BTC/USD', ?, 0.1, 0.1, 0.01, 500, "
                      "'[]', 'abc')", (T0, intent_id, outcome))


def _fill(path: Path, intent_id: int) -> None:
    _live_write(path, "INSERT INTO fills (ts, intent_id, symbol, side, qty, price, notional, fee, slippage_bps, "
                      "realized_pnl) VALUES (?, ?, 'BTC/USD', 'buy', 0.01, 50000, 500, 4, 2, 0)", (T0, intent_id))


def test_only_local_sqlite_live_databases_are_accepted() -> None:
    assert live_sqlite_path("sqlite+aiosqlite:///./data/trading_ai.db") == Path("./data/trading_ai.db")
    with pytest.raises(ValueError):
        live_sqlite_path("postgresql+asyncpg://u:p@db:5432/trading_ai")


def test_normal_live_activity_does_not_stop_the_pipeline(tmp_path: Path) -> None:
    path = _live_db(tmp_path)
    base = snapshot(path)
    _live_write(path, "UPDATE account SET cash = 9000 WHERE id = 1")  # cash moves
    _live_write(path, "INSERT INTO positions (symbol, qty, avg_price, realized_pnl, updated_at) "
                      "VALUES ('BTC/USD', 0.01, 50000, 0, ?)", (T0,))  # a position opens
    _intent(path, 1)  # a pending intent
    _intent(path, 2)
    _decision(path, 2, "approved")
    _fill(path, 2)  # a genuine fill from the live risk service
    recon = reconcile(path, base)
    assert recon.new_fills == 1 and recon.new_decisions == 1


def test_a_fill_without_a_live_risk_decision_stops_the_pipeline(tmp_path: Path) -> None:
    path = _live_db(tmp_path)
    base = snapshot(path)
    _intent(path, 7)
    _fill(path, 7)  # no risk_decisions row: not produced by the live risk service
    with pytest.raises(LiveDatabaseChanged, match="unreconciled"):
        reconcile(path, base)


def test_a_rejected_decision_does_not_reconcile_a_fill(tmp_path: Path) -> None:
    path = _live_db(tmp_path)
    base = snapshot(path)
    _intent(path, 8)
    _decision(path, 8, "rejected")
    _fill(path, 8)
    with pytest.raises(LiveDatabaseChanged, match="unreconciled"):
        reconcile(path, base)


def test_a_schema_change_stops_the_pipeline(tmp_path: Path) -> None:
    path = _live_db(tmp_path)
    base = snapshot(path)
    _live_write(path, "ALTER TABLE account ADD COLUMN note TEXT")
    with pytest.raises(LiveDatabaseChanged, match="schema"):
        reconcile(path, base)


def test_snapshot_round_trips_through_json(tmp_path: Path) -> None:
    snap = snapshot(_live_db(tmp_path))
    assert LiveSnapshot.from_json(snap.to_json()) == snap


def test_live_database_refuses_writes_through_the_shadow_connection(tmp_path: Path) -> None:
    path = _live_db(tmp_path)
    conn = open_agent_connection(path)
    for sql in ("UPDATE account SET cash = 0", "DELETE FROM positions", "CREATE TABLE x (a INT)"):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)
    conn.close()


def _member_meta(altname: str) -> dict[str, Any]:
    return {"altname": altname, "wsname": altname.replace("USD", "/USD").replace("XBT", "XBT"), "quote": "ZUSD",
            "status": "online"}


def _breakout() -> Candles:
    close = np.concatenate((np.linspace(100, 102, 119), [110.0]))
    vol = np.full(120, 10.0)
    vol[-1] = 40.0
    open_ = np.concatenate(([close[0]], close[:-1]))
    return Candles(np.arange(120, dtype=float) * 300, open_, close + 0.5, close - 0.5, close, vol)


class FakeKraken:
    """Public-data stand-in. Records every call so tests can prove what was requested."""

    def __init__(self, candles: dict[str, Candles | None], markets: dict[str, dict[str, Any]] | None = None) -> None:
        self.candles = candles
        self.markets = markets if markets is not None else {
            "XXBTZUSD": _member_meta("XBTUSD"), "SOLUSD": _member_meta("SOLUSD")}
        self.calls: list[str] = []

    async def asset_pairs(self) -> dict[str, dict[str, Any]]:
        self.calls.append("asset_pairs")
        return self.markets

    async def ticker_stats(self, altnames: list[str]) -> dict[str, TickerStats]:
        self.calls.append(f"ticker:{len(altnames)}")
        return {a: TickerStats(bid=109.99, ask=110.01, last=110.0, volume_24h=1e6) for a in altnames}

    async def ohlc(self, altname: str, interval: int) -> list[Any]:
        self.calls.append(f"ohlc:{altname}")
        c = self.candles.get(altname)
        if c is None:
            raise MarketDataError("unavailable")
        return [type("R", (), dict(ts=t, open=o, high=h, low=lo, close=cl, volume=v))()
                for t, o, h, lo, cl, v in zip(c.ts, c.open, c.high, c.low, c.close, c.volume, strict=True)]

    async def depth(self, altname: str, count: int) -> tuple[list[list[float]], list[list[float]]]:
        self.calls.append(f"depth:{altname}")
        return [[109.99, 1e6], [109.0, 1e6]], [[110.01, 1e6], [111.0, 1e6]]


def _service(tmp_path: Path, live: Path, client: Any, *, memory: float | None = 4096.0, notify: Any = None,
             learning: bool = False, weekly_days: float = 7) -> PipelineService:
    cfg = PipelineConfig(enabled=True, memory_floor_mb=150, learning_enabled=learning,
                         weekly_summary_days=weekly_days)
    return PipelineService(
        cfg=cfg,
        pipeline_db=str(tmp_path / "pipeline.db"),
        live_db_url=f"sqlite+aiosqlite:///{live.as_posix()}",
        kraken_budget_db=str(tmp_path / "budget.db"),
        limits_path=str(ROOT / "config" / "shadow_risk_limits.yaml"),
        discovery_cfg=DiscoveryConfig(),
        taker_fee=0.008,
        client=client,
        news_http=httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"articles": []}))),
        notify=notify,
        memory_fn=lambda: memory,
        now=lambda: T0,
    )


async def test_full_shadow_cycle_reconciles_and_leaves_ledger_rows_untouched(tmp_path: Path) -> None:
    live = _live_db(tmp_path)
    fake = FakeKraken({"XBTUSD": _breakout(), "SOLUSD": _breakout()})
    svc = _service(tmp_path, live, fake)
    first = await svc.run_once()  # records the baseline
    second = await svc.run_once()  # reconciles everything since
    assert first.status == second.status == "ran"
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    assert conn.execute("SELECT status FROM pipeline_heartbeat WHERE id = 1").fetchone()[0] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM decision_journal WHERE outcome = 'live_reconciled'").fetchone()[0] == 2
    cov = conn.execute("SELECT value FROM pipeline_state WHERE key = 'coverage'").fetchone()[0]
    conn.close()
    assert '"eligible": 2' in cov
    assert "ohlc:XBTUSD" in fake.calls and "depth:XBTUSD" in fake.calls
    # the shadow connection never wrote: the live account row is exactly what the test inserted
    chk = sqlite3.connect(live)
    assert chk.execute("SELECT cash FROM account WHERE id = 1").fetchone()[0] == 10000
    chk.close()


async def test_a_live_fill_without_a_decision_stops_the_cycle_and_the_service(tmp_path: Path) -> None:
    live = _live_db(tmp_path)
    svc = _service(tmp_path, live, FakeKraken({"XBTUSD": _breakout()}))
    await svc.run_once()
    _intent(live, 9)
    _fill(live, 9)
    with pytest.raises(LiveDatabaseChanged):
        await svc.run_once()


async def test_low_memory_pauses_before_any_market_request(tmp_path: Path) -> None:
    live = _live_db(tmp_path)
    fake = FakeKraken({})
    report = await _service(tmp_path, live, fake, memory=120.0).run_once()
    assert report.status == "paused_memory" and fake.calls == []
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    assert conn.execute("SELECT status FROM pipeline_heartbeat WHERE id = 1").fetchone()[0] == "paused_memory"
    conn.close()


def test_free_memory_probe_returns_a_positive_number_or_none() -> None:
    value = free_memory_mb()
    assert value is None or value > 0


async def test_learning_stays_inactive_by_default(tmp_path: Path) -> None:
    live = _live_db(tmp_path)
    svc = _service(tmp_path, live, FakeKraken({"XBTUSD": _breakout()}))
    await svc.run_once()
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    assert conn.execute("SELECT COUNT(*) FROM decision_journal WHERE outcome LIKE 'learning_%'").fetchone()[0] == 0
    conn.close()


async def test_weekly_summary_is_recorded_only_after_delivery(tmp_path: Path) -> None:
    live = _live_db(tmp_path)
    sent: list[str] = []

    async def good(text: str) -> None:
        sent.append(text)

    svc = _service(tmp_path, live, FakeKraken({}), notify=good)
    await svc.run_once()
    await svc._send_pending_weekly()
    assert len(sent) == 1 and "Weekly pipeline summary" in sent[0]
    await svc.run_once()
    await svc._send_pending_weekly()
    assert len(sent) == 1  # within the week: not sent again

    async def broken(text: str) -> None:
        raise RuntimeError("discord down")

    (tmp_path / "b").mkdir()
    svc2 = _service(tmp_path / "b", live, FakeKraken({}), notify=broken)
    await svc2.run_once()
    with pytest.raises(RuntimeError):
        await svc2._send_pending_weekly()
    conn = sqlite3.connect(tmp_path / "b" / "pipeline.db")
    assert conn.execute("SELECT value FROM pipeline_state WHERE key = 'weekly_summary_at'").fetchone() is None
    conn.close()


def test_display_symbol_maps_kraken_names() -> None:
    assert display_symbol("XBTUSD") == "BTC/USD" and display_symbol("ETHUSD") == "ETH/USD"


def test_exclusion_counts_categorize_reasons() -> None:
    reports = [
        discovery.PairReport("A", "AUSD", "A/USD", "online", 5.0, 0.1, False, ("24h volume 5 below 1,000,000",)),
        discovery.PairReport("B", "BUSD", "B/USD", "online", 5.0, 0.9, False,
                             ("spread 0.9% above 0.5%", "24h volume 5 below 1,000,000")),
    ]
    counts = discovery.exclusion_counts(reports)
    assert counts == {"volume below minimum": 2, "spread above maximum": 1}


# --- supervision -------------------------------------------------------------------------------------------


def test_pipeline_is_not_started_unless_its_flag_is_on() -> None:
    from trading_ai.supervisor.service import Supervisor

    cfg = load_app_config(ROOT / "config" / "app.yaml")
    assert cfg.pipeline.enabled is False
    settings = SimpleNamespace(pipeline_db_path=None)
    assert "pipeline" not in Supervisor(settings, cfg, None).children  # type: ignore[arg-type]
    on_cfg = cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={"enabled": True})})
    assert "pipeline" in Supervisor(settings, on_cfg, None).children  # type: ignore[arg-type]


async def test_pipeline_crash_loop_disables_only_the_pipeline_and_never_pauses_trading(
    sf: SessionFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trading_ai.supervisor.service import Child, Supervisor

    cfg = load_app_config(ROOT / "config" / "app.yaml")
    on_cfg = cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={"enabled": True})})
    settings = SimpleNamespace(pipeline_db_path=str(tmp_path / "missing.db"), telegram_bot_token=None,
                               alert_webhook_url=None, telegram_chat_id=None, orchestrator_database_url=None)
    sup = Supervisor(settings, on_cfg, sf, services=["pipeline"])  # type: ignore[arg-type]
    ch: Child = sup.children["pipeline"]
    ch.restarts = deque([T0 - 10.0] * on_cfg.supervisor.max_restarts_per_hour)
    ch.proc = SimpleNamespace(returncode=1)
    ch.started_at = T0 - 1000
    ch.next_start = T0 + 999
    import trading_ai.supervisor.service as svc_mod

    monkeypatch.setattr(svc_mod, "now_ts", lambda: T0 + 1000)
    await sup.check_children()
    assert ch.disabled is True
    async with sf() as s:
        paused = await get_state(s, TRADING_PAUSED)
    assert not (paused and paused.get("active"))


def test_supervisor_reads_the_pipeline_heartbeat_from_pipeline_db_only(tmp_path: Path) -> None:
    from trading_ai.supervisor.service import Supervisor

    cfg = load_app_config(ROOT / "config" / "app.yaml")
    assert Supervisor(SimpleNamespace(pipeline_db_path=str(tmp_path / "none.db")), cfg, None,  # type: ignore[arg-type]
                      services=[])._pipeline_beat_ts() is None
    db = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db)
    migrate_up(conn, PIPELINE_MIGRATIONS)
    conn.execute("UPDATE pipeline_heartbeat SET ts = ?, status = 'ok' WHERE id = 1", (T0,))
    conn.commit()
    conn.close()
    sup = Supervisor(SimpleNamespace(pipeline_db_path=str(db)), cfg, None, services=[])  # type: ignore[arg-type]
    assert sup._pipeline_beat_ts() == T0
    before = db.read_bytes()
    sup._pipeline_beat_ts()
    assert db.read_bytes() == before


# --- shared LLM budget -------------------------------------------------------------------------------------


def test_shared_budget_counts_every_reservation_and_stops_at_the_cap(tmp_path: Path) -> None:
    b = SharedBudget(str(tmp_path / "llm.db"), now=lambda: T0)
    assert b.reserve("groq", 100, cap_tokens=1000, cap_requests=3)
    assert b.reserve("groq", 100, cap_tokens=1000, cap_requests=3)
    assert b.reserve("groq", 100, cap_tokens=1000, cap_requests=3)
    assert b.reserve("groq", 100, cap_tokens=1000, cap_requests=3) is False
    b.settle("groq", 100, 40)
    assert b.usage("groq") == (240, 3)
    assert b.reserve("gemini", 100, cap_tokens=1000, cap_requests=3)
    b.close()


def test_a_second_process_sees_the_same_budget(tmp_path: Path) -> None:
    path = str(tmp_path / "llm.db")
    a = SharedBudget(path, now=lambda: T0)
    b = SharedBudget(path, now=lambda: T0)
    assert a.reserve("groq", 500, cap_tokens=600, cap_requests=10)
    assert b.reserve("groq", 500, cap_tokens=600, cap_requests=10) is False
    a.close()
    b.close()


def test_budget_resets_on_the_next_utc_day(tmp_path: Path) -> None:
    clock = [T0]
    b = SharedBudget(str(tmp_path / "llm.db"), now=lambda: clock[0])
    assert b.reserve("groq", 900, cap_tokens=1000, cap_requests=5)
    assert b.reserve("groq", 900, cap_tokens=1000, cap_requests=5) is False
    clock[0] += 86400
    assert b.reserve("groq", 900, cap_tokens=1000, cap_requests=5)
    b.close()


def test_estimate_includes_the_completion_reservation() -> None:
    assert estimate_tokens("", "") > 200


def test_config_flag_defaults_are_safe() -> None:
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    assert cfg.pipeline.enabled is False and cfg.pipeline.learning_enabled is False
    assert cfg.pipeline.memory_floor_mb == 150


def test_shadow_runner_refuses_live_mode_again() -> None:
    with pytest.raises(runner.LiveModeRefused):
        runner.require_shadow("live")



def _exit_intent(path: Path, intent_id: int, reason: str, side_weight: float) -> None:
    import json

    _live_write(path, "INSERT INTO order_intents (id, created_at, symbol, target_weight, idempotency_key, reason, "
                      "status) VALUES (?, ?, 'BTC/USD', ?, ?, ?, 'processed')",
                (intent_id, T0, side_weight, f"protect:BTC/USD:{reason}:{intent_id}", json.dumps({"reason": reason})))


@pytest.mark.parametrize("reason", ["stop_loss", "take_profit", "manual_rebalance"])
def test_protective_and_rebalancing_exits_reconcile_and_do_not_stop_the_pipeline(tmp_path: Path, reason: str) -> None:
    path = _live_db(tmp_path)
    base = snapshot(path)
    _exit_intent(path, 31, reason, 0.0)  # an exit is a sell intent with target weight 0
    _live_write(path, "INSERT INTO risk_decisions (ts, intent_id, symbol, outcome, requested_weight, approved_weight, "
                      "quantity, notional, reasons, limits_hash) VALUES (?, 31, 'BTC/USD', 'resized', 0, 0, 0.01, 480, "
                      "'[]', 'abc')", (T0,))  # the live risk service approved it, resized to what was held
    _live_write(path, "INSERT INTO fills (ts, intent_id, symbol, side, qty, price, notional, fee, slippage_bps, "
                      "realized_pnl) VALUES (?, 31, 'BTC/USD', 'sell', 0.01, 48000, 480, 4, 2, 12)", (T0,))
    recon = reconcile(path, base)
    assert recon.new_fills == 1 and recon.new_decisions == 1


def test_a_rebalance_fill_whose_decision_was_rejected_still_stops_the_pipeline(tmp_path: Path) -> None:
    path = _live_db(tmp_path)
    base = snapshot(path)
    _exit_intent(path, 41, "take_profit", 0.0)
    _live_write(path, "INSERT INTO risk_decisions (ts, intent_id, symbol, outcome, requested_weight, approved_weight, "
                      "quantity, notional, reasons, limits_hash) VALUES (?, 41, 'BTC/USD', 'rejected', 0, 0, 0, 0, "
                      "'[]', 'abc')", (T0,))
    _live_write(path, "INSERT INTO fills (ts, intent_id, symbol, side, qty, price, notional, fee, slippage_bps, "
                      "realized_pnl) VALUES (?, 41, 'BTC/USD', 'sell', 0.01, 48000, 480, 4, 2, 12)", (T0,))
    with pytest.raises(LiveDatabaseChanged):
        reconcile(path, base)


async def test_news_keys_never_reach_the_journal_or_the_summary(tmp_path: Path) -> None:
    """A network error whose text includes the full request URL must not leak the key anywhere in pipeline.db."""
    import json as _json

    from trading_ai.pipeline import panel

    secret = "AV_LEAK_CHECK_KEY_9999"
    live = _live_db(tmp_path)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}")  # httpx messages carry the full URL

    svc = _service(tmp_path, live, FakeKraken({}))
    svc._alpha_key = secret
    svc._keys = (secret,)
    svc.news_http = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    await svc.run_once()
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    rows = conn.execute("SELECT outcome, payload FROM decision_journal").fetchall()
    conn.close()
    assert any(o == "news_source_unavailable" for o, _ in rows)
    dump = _json.dumps(rows) + panel.weekly_text(tmp_path / "pipeline.db", T0)
    assert secret not in dump


async def test_pipeline_crash_loop_and_disable_each_send_one_alert_and_never_pause(
    sf: SessionFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import trading_ai.supervisor.service as svc_mod
    from trading_ai.supervisor.service import PIPELINE_LOOP_EXITS, Child, Supervisor

    sent: list[tuple[str, str]] = []

    async def fake_alert(settings: object, key: str, text: str, force: bool = False) -> bool:
        sent.append((key, text))
        return True

    monkeypatch.setattr(svc_mod, "send_alert", fake_alert)
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    on_cfg = cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={"enabled": True})})
    settings = SimpleNamespace(pipeline_db_path=str(tmp_path / "missing.db"))
    sup = Supervisor(settings, on_cfg, sf, services=["pipeline"])  # type: ignore[arg-type]
    ch: Child = sup.children["pipeline"]
    clock = [T0]
    monkeypatch.setattr(svc_mod, "now_ts", lambda: clock[0])

    async def fake_start(child: Child) -> None:  # the "process" exits immediately with code 1
        child.proc = SimpleNamespace(returncode=1)  # type: ignore[assignment]
        child.started_at = clock[0]

    monkeypatch.setattr(sup, "start_child", fake_start)
    ch.proc = SimpleNamespace(returncode=1)  # type: ignore[assignment]
    ch.started_at = T0 - 1
    for _ in range(3000):  # far more exits than the restart limit allows
        await sup.check_children()
        clock[0] += 31  # like the supervisor loop; capped 300 s back-off gives ~11 restarts an hour
        if ch.disabled:
            await sup.check_children()  # further checks after disabling send nothing
            break
    keys = [k for k, _ in sent]
    assert ch.failures >= PIPELINE_LOOP_EXITS and ch.disabled is True
    assert keys == ["pipeline-crash-loop", "pipeline-disabled"]  # exactly one of each
    assert all("Live trading is not paused" in t for _, t in sent)
    async with sf() as s:
        paused = await get_state(s, TRADING_PAUSED)
    assert not (paused and paused.get("active"))


async def test_a_single_pipeline_exit_sends_no_alert(sf: SessionFactory, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_ai.supervisor.service as svc_mod
    from trading_ai.supervisor.service import Supervisor

    sent: list[str] = []

    async def fake_alert(settings: object, key: str, text: str, force: bool = False) -> bool:
        sent.append(key)
        return True

    async def fake_start(child: object) -> None:
        return None

    monkeypatch.setattr(svc_mod, "send_alert", fake_alert)
    monkeypatch.setattr(svc_mod, "now_ts", lambda: T0)
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    on_cfg = cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={"enabled": True})})
    sup = Supervisor(SimpleNamespace(pipeline_db_path=str(tmp_path / "x.db")), on_cfg, sf,  # type: ignore[arg-type]
                     services=["pipeline"])
    monkeypatch.setattr(sup, "start_child", fake_start)
    ch = sup.children["pipeline"]
    ch.proc = SimpleNamespace(returncode=1)  # type: ignore[assignment]
    ch.started_at = T0 - 1
    await sup.check_children()
    assert ch.failures == 1 and sent == []


# --- liveness under the supervisor (regression 2026-11-09: killed as stale before the first cycle finished) ---


async def test_keepalive_refreshes_the_heartbeat_during_a_long_cycle(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_ai.pipeline.service as svc_mod

    monkeypatch.setattr(svc_mod, "KEEPALIVE_S", 0.01)
    svc = _service(tmp_path, _live_db(tmp_path), FakeKraken({}))
    clock = [T0]
    svc.now = lambda: clock[0]
    started = asyncio.Event()

    async def slow_cycle() -> Any:
        started.set()
        await asyncio.sleep(3600)  # far longer than the supervisor's 180 s timeout

    monkeypatch.setattr(svc, "run_once", slow_cycle)
    task = asyncio.create_task(svc.run_forever())
    await started.wait()
    seen = []
    for step in range(3):
        clock[0] = T0 + 100 * (step + 1)
        await asyncio.sleep(0.05)
        conn = sqlite3.connect(tmp_path / "pipeline.db")
        seen.append(conn.execute("SELECT ts, pid, status FROM pipeline_heartbeat WHERE id = 1").fetchone())
        conn.close()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [row[0] for row in seen] == [T0 + 100, T0 + 200, T0 + 300]  # fresh while the cycle is still running
    assert all(row[1] == os.getpid() and row[2] == "never" for row in seen)  # liveness only; status untouched


async def test_a_hung_cycle_times_out_and_is_journaled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_ai.pipeline.service as svc_mod

    monkeypatch.setattr(svc_mod, "CYCLE_TIMEOUT_S", 0.05)
    svc = _service(tmp_path, _live_db(tmp_path), FakeKraken({}))
    calls = []
    real_sleep = asyncio.sleep

    async def hung() -> Any:
        calls.append(1)
        await real_sleep(3600)  # the unpatched sleep: only the timeout can end this

    async def no_backoff(seconds: float) -> None:
        if seconds >= 30:  # the error back-off: stop the test loop here
            raise asyncio.CancelledError
        await real_sleep(seconds)

    monkeypatch.setattr(svc, "run_once", hung)
    monkeypatch.setattr(svc_mod.asyncio, "sleep", no_backoff)
    with pytest.raises(asyncio.CancelledError):
        await svc.run_forever()
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    row = conn.execute("SELECT payload FROM decision_journal WHERE outcome = 'cycle_error'").fetchone()
    status = conn.execute("SELECT status FROM pipeline_heartbeat WHERE id = 1").fetchone()[0]
    conn.close()
    assert calls == [1] and row is not None and "TimeoutError" in row[0] and status == "error"


async def test_supervisor_keeps_a_pipeline_whose_keepalive_is_fresh(sf: SessionFactory, tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    import trading_ai.supervisor.service as sup_mod
    from trading_ai.supervisor.service import Supervisor

    svc = _service(tmp_path, _live_db(tmp_path), FakeKraken({}))
    svc.now = lambda: T0 + 1000
    svc.touch()  # no cycle has finished: status is still 'never'
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    on_cfg = cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={"enabled": True})})
    sup = Supervisor(SimpleNamespace(pipeline_db_path=str(tmp_path / "pipeline.db")), on_cfg, sf,  # type: ignore[arg-type]
                     services=["pipeline"])
    ch = sup.children["pipeline"]
    ch.proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]
    ch.started_at = T0  # started 1,010 s ago: far past the 180 s grace period
    stopped = []

    async def fake_stop(child: object) -> None:
        stopped.append(child)

    monkeypatch.setattr(sup, "stop_child", fake_stop)
    monkeypatch.setattr(sup_mod, "now_ts", lambda: T0 + 1010)
    await sup.check_children()
    assert stopped == []

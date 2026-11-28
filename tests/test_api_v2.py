"""v2 API: onboarding, reconciliation, settings within hard limits, pause/resume, migration,
strategy versions, and the request-only / CSRF boundary."""

from __future__ import annotations

import time
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from tests.desk_fixtures import seed_flat
from tests.v2_helpers import ROOT, Clock, ledger, set_crypto
from trading_ai.api.app import create_app
from trading_ai.api.v2 import V2Context
from trading_ai.core.models import Account, MigrationReport, PaperOrder, Position
from trading_ai.desk.budget import Budget
from trading_ai.risk.limits import load_limits

H = {"X-Trading-AI": "1"}


def _app(cfg, sf):
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                       budget_summary=Budget(cfg.desk, sf).summary))


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


INV = {"assets": [{"symbol": "BTC/USD", "weight": 0.6}, {"symbol": "ETH/USD", "weight": 0.4}],
       "cash_reserve_pct": 0.05, "purchase": {"cadence": "weekly", "weekday": 0, "hour": 11}}
TRD = {"timeframe": "1h", "symbols": ["BTC/USD"], "max_daily_loss_pct": 0.02, "max_order_notional": 1000}


async def _orders(sf) -> int:
    async with sf() as s:
        return int((await s.execute(select(func.count(PaperOrder.id)))).scalar() or 0)


async def test_onboarding_to_reconciled_overview(cfg, sf):
    clock = Clock(time.time())
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    await set_crypto(sf, "ETH/USD", 2_500, clock())
    async with _client(_app(cfg, sf)) as c:
        first = (await c.get("/api/v2/overview")).json()
        assert first["setup_done"] is False
        r = await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "investing", "market": "crypto", "capital": 7000, "config": INV},
            {"mode": "trading", "market": "crypto", "capital": 3000, "config": TRD}]})
        assert r.status_code == 200, r.text
        await ledger(cfg, sf, clock).step()
        ov = (await c.get("/api/v2/overview")).json()
    assert ov["setup_done"] is True
    assert {b["id"] for b in ov["books"]} == {"investing:crypto", "trading:crypto"}
    comb = ov["combined"]
    assert comb["equity"] == pytest.approx(10_000) and comb["net_contributed"] == pytest.approx(10_000)
    assert comb["pnl"] == pytest.approx(0) and comb["reconciles"] is True
    inv = next(b for b in ov["books"] if b["mode"] == "investing")
    assert [a["kind"] for a in inv["next_actions"]][0] == "scheduled purchase"


async def test_settings_cannot_exceed_hard_limits_and_create_versions(cfg, sf):
    async with _client(_app(cfg, sf)) as c:
        await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "trading", "market": "crypto", "capital": 3000, "config": TRD}]})
        bad = await c.post("/api/v2/books/trading:crypto/config", headers=H,
                           json={"config": dict(TRD, max_daily_loss_pct=0.5)})
        assert bad.status_code == 422 and "hard limit" in str(bad.json())
        india = await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "trading", "market": "in", "capital": 1000, "config": dict(TRD, symbols=["NSE:INFY"])}]})
        assert india.status_code == 422 and "no intraday price feed" in str(india.json())
        ok = await c.post("/api/v2/books/trading:crypto/config", headers=H, json={"config": dict(TRD, max_daily_loss_pct=0.01)})
        assert ok.json()["version"] == 2


async def test_mutations_need_header_same_origin_and_never_create_buys(cfg, sf):
    clock = Clock(time.time())
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    async with _client(_app(cfg, sf)) as c:
        assert (await c.post("/api/v2/books/trading:crypto/control", json={"action": "pause"})).status_code == 403
        assert (await c.post("/api/v2/books/trading:crypto/control", json={"action": "pause"},
                             headers={**H, "Origin": "https://evil.example"})).status_code == 403
        assert (await c.post("/api/v2/books/trading:crypto/control", content=b'{"action":"pause"}',
                             headers={**H, "Content-Type": "text/plain"})).status_code == 415
        before = await _orders(sf)
        await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "trading", "market": "crypto", "capital": 3000, "config": TRD}]})
        for path, body in (("/api/v2/books/trading:crypto/contribute", {"amount": 10, "idempotency_key": uuid.uuid4().hex}),
                           ("/api/v2/books/trading:crypto/config", {"config": TRD}),
                           ("/api/v2/books/trading:crypto/control", {"action": "pause"}),
                           ("/api/v2/books/trading:crypto/control", {"action": "resume"})):
            assert (await c.post(path, headers=H, json=body)).status_code == 200
        await ledger(cfg, sf, clock).step()
        assert await _orders(sf) == before  # no user route created an order
        big = await c.post("/api/v2/books/trading:crypto/contribute",
                           headers={**H, "Content-Type": "application/json"}, content=b"{" + b" " * 70_000 + b"}")
        assert big.status_code == 413


async def test_pause_preview_and_pause_leave_other_book_running(cfg, sf):
    clock = Clock(time.time())
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    async with _client(_app(cfg, sf)) as c:
        await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "investing", "market": "crypto", "capital": 7000, "config": INV},
            {"mode": "trading", "market": "crypto", "capital": 3000, "config": TRD}]})
        led = ledger(cfg, sf, clock)
        await led.step()
        prev = (await c.get("/api/v2/books/trading:crypto/pause-preview?flatten=true")).json()
        assert any("Other books are not affected" in e for e in prev["effects"])
        await c.post("/api/v2/books/trading:crypto/control", headers=H, json={"action": "pause"})
        await led.step()
        ov = (await c.get("/api/v2/overview")).json()
    status = {b["id"]: b["status"] for b in ov["books"]}
    assert status == {"investing:crypto": "active", "trading:crypto": "paused"}
    tr = next(b for b in ov["books"] if b["id"] == "trading:crypto")
    assert all(a.get("suspended") for a in tr["next_actions"])


async def test_legacy_portfolio_migrates_and_reconciles(cfg, sf):
    from trading_ai.core.migrate import run_migrations

    now = time.time()
    async with sf() as s:  # a pre-upgrade single account with history
        s.add(Account(id=1, cash=5476.51, starting_cash=10_000, peak_equity=10_000, day="2026-11-12",
                      day_start_equity=10_000, updated_at=now))
        s.add(Position(symbol="BTC/USD", qty=0.03242, avg_price=69790.89, realized_pnl=12.5, updated_at=now))
        await s.commit()
    async with sf() as s:  # the test DB was created fresh: re-run the snapshot step for this data
        from trading_ai.core.models import SchemaMigration
        await s.execute(SchemaMigration.__table__.delete().where(SchemaMigration.version == 3))
        await s.execute(MigrationReport.__table__.delete())
        await s.commit()
    await run_migrations(sf.kw["bind"])
    clock = Clock(now)
    await set_crypto(sf, "BTC/USD", 69_000, now)
    async with _client(_app(cfg, sf)) as c:
        ov = (await c.get("/api/v2/overview")).json()
        assert ov["legacy"]["status"] == "pending_assignment"
        assert any("pre-upgrade portfolio" in a["text"] for a in ov["attention"])
        await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "trading", "market": "crypto", "capital": 0, "config": TRD}], "assign_legacy_to": "trading:crypto"})
        await ledger(cfg, sf, clock).step()
        ov = (await c.get("/api/v2/overview")).json()
    lg = ov["legacy"]
    assert lg["status"] == "assigned" and lg["reconciled"] is True and lg["difference"] == pytest.approx(0)
    book = next(b for b in ov["books"] if b["id"] == "trading:crypto")
    assert book["cash"] == pytest.approx(5476.51) and book["net_contributed"] == pytest.approx(10_000)
    assert book["positions"][0]["qty"] == pytest.approx(0.03242) and book["positions"][0]["stop"] is not None
    # P&L continuity: book P&L == legacy equity - legacy starting cash, at the same mark
    assert book["pnl"] == pytest.approx(5476.51 + 0.03242 * 69_000 - 10_000, rel=1e-6)
    async with sf() as s:  # the legacy rows themselves are untouched
        assert (await s.get(Account, 1)).cash == pytest.approx(5476.51)


async def test_strategy_candidate_evaluate_approve_rollback(cfg, sf):
    now = time.time()
    for sym, px in (("BTC/USD", 50_000.0),):
        await seed_flat(sf, sym, now, 60, n=900, price=px)
    async with _client(_app(cfg, sf)) as c:
        await c.post("/api/v2/setup", headers=H, json={"books": [
            {"mode": "trading", "market": "crypto", "capital": 3000, "config": TRD}]})
        await ledger(cfg, sf, Clock(now)).step()
        r = await c.post("/api/v2/books/trading:crypto/evaluate", headers=H,
                         json={"config": dict(TRD, exits={"stop_atr_mult": 3.0, "target_r": 2.5, "max_hold_hours": 72})})
        assert r.status_code == 200, r.text
        sv = r.json()
        assert sv["label"].startswith("REPLAY") and sv["verdict"]["reasons"]
        assert sv["status"] in ("pending_approval", "rejected")
        if sv["status"] == "rejected":
            assert (await c.post(f"/api/v2/strategies/{sv['id']}/approve", headers=H, json={})).status_code == 409
        await c.post("/api/v2/books/trading:crypto/config", headers=H, json={"config": dict(TRD, max_order_notional=500)})
        rb = (await c.post("/api/v2/books/trading:crypto/rollback", headers=H, json={})).json()
        assert rb == {"ok": True, "config_version": 3, "restored_from": 1}
        book = (await c.get("/api/v2/books/trading:crypto")).json()
    assert book["config"]["max_order_notional"] == 1000 and book["config_version"] == 3
    assert [h["version"] for h in book["config_history"]] == [3, 2, 1]  # history is append-only


async def test_older_engine_strategy_decided_from_the_dashboard(cfg, sf):
    """The older engine's candidates show their real test result and are approved or rejected from the
    dashboard (the same human decision as `trading-ai strategy approve|reject N`)."""
    from trading_ai.strategies import registry

    bt = {"accepted": True, "reasons": ["beat champion in 2/3 folds with acceptable drawdown"], "folds": [],
          "candidate": {"total_return": -0.077, "max_drawdown": 0.09, "n_trades": 40},
          "champion": {"total_return": -0.081, "max_drawdown": 0.1, "n_trades": 42}}
    async with sf() as s:
        champ = await registry.ensure_default_champion(s, "trend_following")
        a, _ = await registry.create_version(s, "trend_following", {"fast_ema": 10, "slow_ema": 52},
                                             status=registry.PENDING_APPROVAL, created_by="researcher", backtest=bt)
        b, _ = await registry.create_version(s, "trend_following", {"fast_ema": 15, "slow_ema": 52},
                                             status=registry.PENDING_APPROVAL, created_by="researcher", backtest=bt)
        await s.commit()
        old, rej, win = champ.id, a.id, b.id
    async with _client(_app(cfg, sf)) as c:
        rows = {r["id"]: r for r in (await c.get("/api/strategies")).json()}
        assert rows[rej]["tested"]["return"] == -0.077 and rows[rej]["tested"]["current_return"] == -0.081
        assert rows[old]["tested"] is None
        url = "/api/v2/legacy-strategies/{}/{}"
        assert (await c.post(url.format(rej, "reject"), json={})).status_code == 403  # no CSRF header
        assert (await c.post(url.format(rej, "reject"), headers=H, json={})).json()["status"] == "rejected"
        assert (await c.post(url.format(rej, "approve"), headers=H, json={})).status_code == 409
        assert (await c.post(url.format(win, "approve"), headers=H, json={})).json()["status"] == "champion"
        assert (await c.post(url.format(old, "reject"), headers=H, json={})).status_code == 409  # retired
        assert (await c.post(url.format(999, "approve"), headers=H, json={})).status_code == 409
        rows = {r["id"]: r["status"] for r in (await c.get("/api/strategies")).json()}
    assert rows == {old: "retired", rej: "rejected", win: "champion"}

"""Monthly goal, the "why no trades" summary, and owner config that survives updates."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from sqlalchemy import select

from tests.v2_helpers import ROOT
from trading_ai.api.app import create_app
from trading_ai.api.goal_view import chain_targets, feasibility, month_bounds, month_key, next_month
from trading_ai.api.v2 import V2Context
from trading_ai.api.why_view import GROUPS, reason_code, summarize
from trading_ai.core.config import load_app_config, local_overlay_path
from trading_ai.core.models import Book, BookSnapshot, Decision, ScanTally
from trading_ai.core.timeutil import now_ts
from trading_ai.desk.budget import Budget
from trading_ai.desk.scheduler import Scheduler
from trading_ai.risk.limits import load_limits

H = {"X-Trading-AI": "1"}
OWNER = [{"name": "Plan A", "amount": 200}, {"name": "Plan B", "amount": 99}]


def _app(cfg: Any, sf: Any) -> Any:
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                       budget_summary=Budget(cfg.desk, sf).summary))


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


# ---------------------------------------------------------------- pure parts
def test_months() -> None:
    assert next_month("2026-12") == "2027-01" and next_month("2026-02") == "2026-03"
    a, b = month_bounds("2026-02")
    assert month_key(a) == "2026-02" and month_key(b) == "2026-03" and (b - a) == 28 * 86400


def test_target_climbs_only_after_a_met_month_and_never_below_the_base() -> None:
    # the month the goal is set never raises it (part of its profit came before the goal existed)
    assert chain_targets(100, True, 0.1, [120, 50, 115, None]) == [100, 100, 100, 110]
    assert chain_targets(100, True, 0.1, [0, 100, 110, 1]) == [100, 100, 110, 121]
    assert chain_targets(100, False, 0.1, [500, 500, 500]) == [100, 100, 100]
    assert chain_targets(100, True, 0.25, [None, 100, None]) == [100, 100, 125]


@pytest.mark.parametrize(("target", "capital", "got", "days", "verdict"), [
    (800.0, None, 0.01, 90, "no_capital"),
    (800.0, 16_600.0, None, 90, "too_early"),
    (50.0, 16_600.0, 0.02, 10, "too_early"),             # under 30 days of record
    (50.0, 16_600.0, -0.01, 90, "not_realistic_now"),
    (50.0, 16_600.0, 0.0, 90, "not_realistic_now"),
    (50.0, 16_600.0, 0.01, 90, "realistic"),             # needs 0.3% a month, made 1%
    (250.0, 16_600.0, 0.01, 90, "stretch"),              # needs 1.5%: within twice the record and under 3%
    (800.0, 16_600.0, 0.01, 90, "not_realistic"),       # needs 4.8% a month
    (800.0, 16_600.0, 0.10, 90, "not_realistic"),       # a lucky record never blesses a 4.8%-a-month goal
    (200.0, 16_600.0, 0.02, 90, "stretch"),              # 1.2%: above the 1% ceiling for "realistic"
])
def test_verdicts(target: float, capital: float | None, got: float | None, days: float, verdict: str) -> None:
    assert feasibility(target, capital, got, days)["verdict"] == verdict


def test_feasibility_numbers() -> None:
    f = feasibility(800.0, 16_600.0, 0.01, 90, trading_capital=4_000.0)
    assert f["need_monthly"] == pytest.approx(800.0 / 16_600)
    assert f["need_yearly"] == pytest.approx(12 * 800.0 / 16_600)  # not compounded
    assert f["capital_needed"] == pytest.approx(80_000)
    assert f["need_monthly_trading"] == pytest.approx(800.0 / 4_000)
    assert feasibility(100.0, 10_000.0, -0.01, 90)["capital_needed"] is None  # no positive record: no estimate
    assert feasibility(100.0, 10_000.0, 0.02, 5)["capital_needed"] is None    # too short a record


@pytest.mark.parametrize(("status", "final", "degraded", "code"), [
    ("executed", {}, None, "traded"),
    ("deferred", {"action": "defer"}, None, "low_confidence"),
    ("skipped", {"reason": "code plan: target move 4.29% is below 3x the round-trip cost (1.64%): no edge after fees"},
     None, "cost_gate"),
    ("skipped", {"reason": "rules: trend filter not met (EMA20 not above EMA50, or RSI 70+)"}, None, "trend_filter"),
    ("skipped", {"reason": "strategist did not propose an entry"}, None, "ai_no_edge"),
    ("skipped", {"action": "skip", "rationale": "nothing here"}, None, "ai_no_edge"),
    ("deferred", {"action": "defer"}, ["lead unavailable: timeout"], "ai_unavailable"),
    ("skipped", {"reason": "circuit breaker: 3 consecutive losing trades"}, None, "breaker"),
    ("skipped", {"reason": "max open positions reached"}, None, "max_positions"),
    ("skipped", {"reason": "price data is stale"}, None, "stale_data"),
    ("expired", {}, None, "expired"),
    ("failed", {}, None, "other"),
    ("skipped", {"reason": "something new"}, None, "other"),
])
def test_reason_codes(status: str, final: dict[str, Any], degraded: list[str] | None, code: str) -> None:
    assert reason_code(status, final, degraded) == code
    assert code in GROUPS


def test_summary_counts_add_up_and_report_the_cost_gap() -> None:
    rows = [Decision(status="skipped", trigger={"setup": "trend_pullback", "fee_rate": 0.0082},
                     final={"reason": f"code plan: target move {m}% is below 3x the round-trip cost (1.64%): x"})
            for m in (2.0, 3.0, 4.0)]
    rows.append(Decision(status="executed", trigger={"setup": "volume_breakout"}, final={}))
    rows.append(Decision(status="skipped", trigger={}, final={"reason": "a reason nobody mapped"}))
    out = summarize(rows)
    assert out["groups"]["cost_gate"] == 3 and out["groups"]["other"] == 1 and out["taken"] == 1
    assert sum(out["groups"].values()) == out["decisions"] == 5
    assert out["dominant"] == "cost_gate"
    assert out["median_target_pct"] == 3.0 and out["round_trip_pct"] == 1.64
    empty = summarize([])
    assert empty["dominant"] is None and empty["round_trip_pct"] is None and empty["decisions"] == 0


# ---------------------------------------------------------------- API
async def _book_with_record(sf: Any, profit: float) -> None:
    now = now_ts()
    async with sf() as s:
        s.add(Book(id="trading:crypto", mode="trading", market="crypto", currency="USD", status="active",
                   cash=1000.0 + profit, net_contributed=1000.0, realized_pnl=profit - 10, fees_paid=0.0, peak_equity=1000.0, day="",
                   day_start_equity=1000.0, day_start_contributed=1000.0, created_at=now - 90 * 86400, updated_at=now))
        s.add(BookSnapshot(ts=now - 90 * 86400, book_id="trading:crypto", equity=1000.0, cash=1000.0,
                           positions_value=0.0, net_contributed=1000.0, realized_pnl=0.0, unrealized_pnl=0.0))
        s.add(BookSnapshot(ts=now - 60, book_id="trading:crypto", equity=1000.0 + profit, cash=1000.0 + profit - 50,
                           positions_value=50.0, net_contributed=1000.0, realized_pnl=profit - 10,
                           unrealized_pnl=10.0))
        await s.commit()


async def test_goal_set_read_edit_remove(cfg: Any, sf: Any) -> None:
    await _book_with_record(sf, 30.0)
    async with _client(_app(cfg, sf)) as c:
        assert (await c.get("/api/v2/goal")).json() == {"goal": None, "paper": True}
        assert (await c.put("/api/v2/goal", json={"items": OWNER})).status_code == 403  # no CSRF header
        assert (await c.put("/api/v2/goal", headers=H, json={"items": [], "monthly": None})).status_code == 422
        assert (await c.put("/api/v2/goal", headers=H, json={"items": OWNER, "x": 1})).status_code == 422
        assert (await c.put("/api/v2/goal", headers=H, json={"items": [{"name": " ", "amount": 5}]})).status_code == 422
        assert (await c.put("/api/v2/goal", headers=H, json={"monthly": 5, "raise_pct": 0})).status_code == 422
        assert (await c.put("/api/v2/goal", headers=H, json={"monthly": 5, "raise_pct": 101})).status_code == 422
        got = (await c.put("/api/v2/goal", headers=H,
                           json={"items": OWNER, "raise_on": True, "raise_pct": 15})).json()
        assert got["goal"]["monthly"] == 299.0 and got["goal"]["raise_on"] is True and got["paper"] is True
        assert got["goal"]["raise_pct"] == 15
        m = got["month"]
        assert m["target"] == 299.0 and m["first_month"] is True and 0 <= m["days_left"] <= 31
        assert m["made"] == pytest.approx(30.0)
        assert m["locked_in"] == pytest.approx(20.0) and m["open"] == pytest.approx(10.0)
        f = got["feasibility"]
        assert f["capital"] == pytest.approx(1000.0) and f["trading_capital"] == pytest.approx(1000.0)  # money put in
        assert f["verdict"] == "not_realistic"  # needs ~30% a month
        assert f["got_monthly"] == pytest.approx(0.03 / (90 / 30.44), rel=1e-3)
        assert got["record"]["profit"] == pytest.approx(30.0)
        since = got["goal"]["since"]
        edited = (await c.put("/api/v2/goal", headers=H, json={"items": OWNER[:1]})).json()
        assert edited["goal"]["monthly"] == 200.0 and edited["goal"]["since"] == since
        assert edited["goal"]["raise_on"] is False and edited["goal"]["raise_pct"] == 10
        assert (await c.request("DELETE", "/api/v2/goal", headers=H, json={})).json()["goal"] is None
        assert (await c.get("/api/v2/goal")).json()["goal"] is None


async def test_lab_book_counts_in_totals_but_not_as_a_trading_book(cfg: Any, sf: Any) -> None:
    await _book_with_record(sf, 30.0)
    now = now_ts()
    async with sf() as s:
        s.add(Book(id="lab:crypto", mode="trading", market="crypto", currency="USD", status="active", cash=500.0,
                   net_contributed=500.0, realized_pnl=0.0, fees_paid=0.0, peak_equity=500.0, day="",
                   day_start_equity=500.0, day_start_contributed=500.0, created_at=now - 86400, updated_at=now))
        await s.commit()
    async with _client(_app(cfg, sf)) as c:
        got = (await c.put("/api/v2/goal", headers=H, json={"monthly": 100})).json()
        ov = (await c.get("/api/v2/overview")).json()["combined"]
    f = got["feasibility"]
    assert f["capital"] == pytest.approx(ov["net_contributed"]) == pytest.approx(1500.0)  # same basis as Home
    assert got["record"]["profit"] == pytest.approx(ov["pnl"])
    assert f["trading_capital"] == pytest.approx(1000.0)


async def test_goal_without_books_cannot_be_judged(cfg: Any, sf: Any) -> None:
    async with _client(_app(cfg, sf)) as c:
        got = (await c.put("/api/v2/goal", headers=H, json={"monthly": 100})).json()
        assert got["feasibility"]["verdict"] == "no_capital" and got["month"]["made"] is None


async def test_why_summary_route(cfg: Any, sf: Any) -> None:
    now = now_ts()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    async with sf() as s:
        for i, (st, fin) in enumerate([
                ("skipped", {"reason": "code plan: target move 2.5% is below 3x the round-trip cost (1.64%): no edge"}),
                ("deferred", {"action": "defer"}), ("executed", {})]):
            s.add(Decision(event_key=f"k{i}", book_id="trading:crypto", symbol="BTC/USD", kind="trade_entry",
                           trigger={"setup": "trend_pullback", "fee_rate": 0.0082}, status=st, final=fin,
                           created_at=now - 3600))
        s.add(Decision(event_key="old", book_id="trading:crypto", symbol="BTC/USD", kind="trade_entry",
                       trigger={}, status="skipped", final={}, created_at=now - 40 * 86400))
        s.add(ScanTally(book_id="trading:crypto", day=day, counts={"screened": 40, "no_setup": 37, "setup": 3},
                        first_ts=now - 7200, updated_at=now))
        s.add(ScanTally(book_id="trading:crypto", day="2020-01-01", counts={"screened": 999},
                        first_ts=now - 9e7, updated_at=now - 9e7))
        await s.commit()
    async with _client(_app(cfg, sf)) as c:
        out = (await c.get("/api/v2/books/trading:crypto/why?days=14")).json()
        assert out["decisions"] == 3 and out["taken"] == 1 and out["groups"]["low_confidence"] == 1
        assert out["groups"]["cost_gate"] == 1 and out["round_trip_pct"] == 1.64
        assert out["ratio"] == 3 and out["hurdle_pct"] == 4.92  # from the decisions, even if settings changed since
        assert out["scan"] == {"screened": 40, "no_setup": 37, "setup": 3}  # the 2020 row is outside the window
        assert out["confidence_floor"] == 0.55 and out["days"] == 14
        assert (await c.get("/api/v2/books/investing:crypto/why")).status_code == 404
        assert (await c.get("/api/v2/books/trading:crypto/why?days=0")).status_code == 422


async def test_scan_tally_counts_each_bar_once(sf: Any) -> None:
    clock = [1_800_000_000.0]
    sched = Scheduler(cfg=None, sf=sf, desk=None, hard={}, fees=None, clock=lambda: clock[0])  # type: ignore[arg-type]
    for _ in range(3):  # the scan repeats on the same bar every few seconds
        await sched._tally("trading:crypto", "screened", ("BTC/USD", 100))
    await sched._tally("trading:crypto", "screened", ("BTC/USD", 200))
    await sched._tally("trading:crypto", "no_setup", ("BTC/USD", 200))
    async with sf() as s:
        rows = list((await s.execute(select(ScanTally))).scalars())
    assert len(rows) == 1 and rows[0].counts == {"screened": 2, "no_setup": 1}


# ---------------------------------------------------------------- updates keep the owner's changes
def test_local_overlay_survives_updates(tmp_path: Path) -> None:
    base = yaml.safe_load((ROOT / "config" / "app.yaml").read_text(encoding="utf-8"))
    p = tmp_path / "app.yaml"
    p.write_text(yaml.safe_dump(base), encoding="utf-8")
    assert local_overlay_path(p).name == "app.local.yaml"
    plain = load_app_config(p)
    local_overlay_path(p).write_text("desk:\n  max_consecutive_losses: 7\n", encoding="utf-8")
    over = load_app_config(p)
    assert over.desk.max_consecutive_losses == 7
    assert over.desk.loss_cooldown_hours == plain.desk.loss_cooldown_hours  # untouched keys keep the shipped value
    local_overlay_path(p).write_text("- not a mapping\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_app_config(p)


def test_overlay_is_never_shipped() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "config/*.local.yaml" in ignored

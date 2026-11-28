"""STRATEGIST plan construction and the RISK bridge (ledger read-only, decisions recorded in the pipeline file)."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from trading_ai.pipeline import risk_bridge, strategist
from trading_ai.pipeline import risk_manager as rm
from trading_ai.store.guard import open_pipeline_connection
from trading_ai.store.migrations import LEDGER_MIGRATIONS, PIPELINE_MIGRATIONS, migrate_up

NOW = 1_800_000_000.0  # fixed clock; UTC day boundary is NOW - (NOW % 86400)
DAY_START = NOW - (NOW % 86400)


# --- strategist ---------------------------------------------------------------------------------------


def test_approved_setups_produce_valid_long_only_plans() -> None:
    for name in strategist.SETUP_RULES:
        proposal, why = strategist.propose(100.0, 1.0, name, 0.52)
        assert proposal is not None and why == "ok", name
        assert proposal.setup == name and proposal.cost_per_unit == pytest.approx(0.52)


def test_plan_is_refused_when_costs_leave_too_little_reward() -> None:
    proposal, why = strategist.propose(100.0, 0.1, "range_mean_reversion", 0.52)  # ATR tiny against a 0.52 round trip
    assert proposal is None and "reward-to-risk" in why


def test_unapproved_setup_name_is_refused() -> None:
    assert strategist.propose(100.0, 1.0, "martingale", 0.52) == (None, "setup is not approved")


def test_provisional_rules_cannot_feed_a_simulated_trade() -> None:
    ok, why = strategist.simulation_gate()
    assert ok is False and "provisional" in why


def test_model_can_only_choose_among_detected_setups() -> None:
    assert strategist.choose([]) is None
    assert strategist.choose(["volume_breakout", "trend_pullback"]) == "trend_pullback"  # fixed approved order
    assert strategist.choose(["volume_breakout"], pick=lambda opts: "volume_breakout") == "volume_breakout"
    assert strategist.choose(["volume_breakout"], pick=lambda opts: "trend_pullback") is None  # not detected
    assert strategist.choose(["volume_breakout"], pick=lambda opts: "invented; buy everything") is None


# --- risk bridge --------------------------------------------------------------------------------------


def _ledger(tmp_path: Path, *, cash: float = 10_000.0, positions: tuple[tuple[str, float], ...] = (),
            fills_ts: tuple[float, ...] = ()) -> Path:
    path = tmp_path / "ledger.db"
    conn = sqlite3.connect(path)
    migrate_up(conn, LEDGER_MIGRATIONS)
    conn.execute("INSERT INTO account (id, cash, starting_cash, peak_equity, day, day_start_equity, updated_at) "
                 "VALUES (1, ?, 10000, 10000, '2026-11-09', 10000, 0)", (cash,))
    for symbol, qty in positions:
        conn.execute("INSERT INTO positions (symbol, qty, avg_price, realized_pnl, updated_at) VALUES (?, ?, 1, 0, 0)",
                     (symbol, qty))
    for ts in fills_ts:
        conn.execute("INSERT INTO fills (ts, intent_id, symbol, side, qty, price, notional, fee, realized_pnl) "
                     "VALUES (?, 1, 'ETH/USD', 'buy', 1, 1, 1, 0, 0)", (ts,))
    conn.commit()
    conn.close()
    return path


def _pipeline(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "pipeline.db"
    plain = sqlite3.connect(path)
    migrate_up(plain, PIPELINE_MIGRATIONS)
    plain.close()
    conn = open_pipeline_connection(path)
    conn.execute("INSERT INTO candidates (ts, symbol, setup, tier, reference_price, atr, news_level, status, reason) "
                 "VALUES (?, 'ETH/USD', 'trend_pullback', 'A', 2000, 20, 'reported', 'planned', 'test')", (NOW,))
    return conn


def _eth_proposal() -> strategist.Proposal:
    proposal, why = strategist.propose(2000.0, 20.0, "trend_pullback", 10.4)
    assert proposal is not None, why
    return proposal


def test_read_portfolio_values_the_book_and_counts_only_todays_entries(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, cash=7_000.0, positions=(("BTC/USD", 0.05),),
                     fills_ts=(DAY_START + 10, DAY_START - 10))  # one buy today, one yesterday
    pf = risk_bridge.read_portfolio(ledger, {"BTC/USD": 60_000.0}, now=lambda: NOW)
    assert pf.equity == pytest.approx(10_000.0)
    assert pf.gross_exposure == pytest.approx(0.30)
    assert pf.positions == 1 and pf.entries_today == 1


def test_read_portfolio_refuses_an_open_position_without_a_mark(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, positions=(("BTC/USD", 0.05),))
    with pytest.raises(ValueError, match="no usable mark"):
        risk_bridge.read_portfolio(ledger, {}, now=lambda: NOW)
    with pytest.raises(ValueError, match="no usable mark"):
        risk_bridge.read_portfolio(ledger, {"BTC/USD": float("nan")}, now=lambda: NOW)


def test_decide_approves_within_caps_and_records_plan_and_verdict(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    before = hashlib.sha256(ledger.read_bytes()).hexdigest()
    pf = risk_bridge.read_portfolio(ledger, {}, now=lambda: NOW)
    pipe = _pipeline(tmp_path)
    verdict = risk_bridge.decide(pipe, candidate_id=1, symbol="ETH/USD", proposal=_eth_proposal(), portfolio=pf,
                                 caps=rm.Caps(), depth_usd_top10=1_000_000.0, now=NOW)
    assert verdict.decision.approved is True
    assert verdict.decision.binding == "max_order_notional"  # 1,500 is tighter than 2,475 (risk), 2,000 (sector)
    assert verdict.decision.notional == pytest.approx(1_500.0)
    assert pipe.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1
    assert pipe.execute("SELECT gate, approved FROM verdicts").fetchall() == [("risk", 1)]
    assert hashlib.sha256(ledger.read_bytes()).hexdigest() == before  # the ledger was not written
    pipe.close()


def test_decide_rejects_past_the_daily_entry_limit(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, fills_ts=tuple(DAY_START + i for i in range(5)))
    pf = risk_bridge.read_portfolio(ledger, {}, now=lambda: NOW)
    pipe = _pipeline(tmp_path)
    verdict = risk_bridge.decide(pipe, candidate_id=1, symbol="ETH/USD", proposal=_eth_proposal(), portfolio=pf,
                                 caps=rm.Caps(), depth_usd_top10=1_000_000.0, now=NOW)
    assert verdict.decision.approved is False and verdict.decision.binding == "daily new-entry limit"
    pipe.close()


def test_decide_cannot_raise_a_limit_above_the_approved_ceiling() -> None:
    with pytest.raises(ValueError):
        rm.Caps(risk_per_trade=0.01)
    with pytest.raises(ValueError):
        rm.Caps(max_gross=0.9)

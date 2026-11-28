"""The gate between a Lab finding and paper trading: candidate rule, forward checks, state, and that the forward
runs only use bars the Lab did not see as evidence."""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pytest

from trading_ai.lab import gate
from trading_ai.lab import longshort as ls

SRC = Path(__file__).resolve().parents[1] / "src" / "trading_ai" / "lab" / "gate.py"


def _result(label="robust", hold_sr=1.0, dsr=0.999):
    return {"verdict": {"label": label}, "holdout": {"sharpe": hold_sr}, "deflated_sharpe": {"dsr": dsr}}


def test_candidate_bar_counts_at_least_fifteen_families():
    assert gate.candidate_bar(1) == pytest.approx(1 - 0.05 / 15)
    assert gate.candidate_bar(15) == gate.candidate_bar(3)
    assert gate.candidate_bar(50) == pytest.approx(1 - 0.05 / 50)


def test_candidate_needs_robust_positive_holdout_and_the_bar():
    assert gate.candidate(_result(), 15)["ok"]
    for bad in (_result(label="mixed"), _result(hold_sr=-0.1), _result(hold_sr=None), _result(dsr=0.99),
                _result(dsr=float("nan"))):
        out = gate.candidate(bad, 15)
        assert not out["ok"] and out["reasons"]
    # more families tried raises the bar
    assert gate.candidate(_result(dsr=0.998), 15)["ok"] and not gate.candidate(_result(dsr=0.998), 40)["ok"]


def test_check_needs_trades_t_and_beating_holding():
    rng = np.random.default_rng(0)
    good = rng.normal(0.004, 0.01, 90)
    assert gate.check(gate.Forward(good, 8, None))["pass"]
    assert not gate.check(gate.Forward(good, 5, None))["pass"]  # too few trades
    assert not gate.check(gate.Forward(good, 8, 10.0))["pass"]  # holding did better
    assert not gate.check(gate.Forward(-good, 8, None))["pass"]
    assert gate.t_stat(np.zeros(5)) == 0.0 and gate.t_stat(np.array([0.1])) == 0.0


def test_state_after_checkpoints():
    assert gate.state_after(30, {}) == "waiting"
    assert gate.state_after(60, {60: True}) == "confirmed"
    assert gate.state_after(90, {60: False}) == "waiting"
    assert gate.state_after(120, {60: False, 90: False, 120: True}) == "confirmed"
    assert gate.state_after(120, {60: False, 90: False, 120: False}) == "expired"
    assert gate.state_after(200, {}) == "expired"


def test_forward_longshort_ignores_what_happens_after_the_window():
    rng = np.random.default_rng(4)
    px = 100 * np.cumprod(1 + rng.normal(0, 0.02, (400, 5)), axis=0)
    ts = np.arange(400) * 86400.0
    s = ls.setup_for("us", tuple("ABCDE"), 252, 3.0)
    later = px.copy()
    later[361:] *= 1.7  # only after bar 360
    p = {"lookback": 5.0, "hold": 1.0}
    a = gate.forward_longshort("stat_arb", p, px, ts, s, 300, 360)
    b = gate.forward_longshort("stat_arb", p, later, ts, s, 300, 360)
    assert np.allclose(a.returns, b.returns) and a.trades == b.trades and a.hold_return is None
    assert a.bars == 60  # one return per new bar, 300..359


def test_forward_single_ignores_what_happens_after_the_window(limits):
    from tests.test_lab import setup_for, walk
    from trading_ai.lab.strategies import MACrossover
    from trading_ai.strategies.base import Candles

    c = {"A": walk(400, 1), "B": walk(400, 2)}
    bumped = {k: Candles(v.ts, v.open, v.high, v.low, np.where(np.arange(400) > 360, v.close * 1.5, v.close), v.volume)
              for k, v in c.items()}
    s = setup_for(c, limits)
    strat = MACrossover({"fast": 10, "slow": 40})
    a = gate.forward_single(strat, c, s, 300, 360)
    b = gate.forward_single(strat, bumped, s, 300, 360)
    assert np.allclose(a.returns, b.returns) and a.trades == b.trades and a.hold_return == b.hold_return
    assert a.bars == 60 and a.hold_return is not None


def test_gate_is_computation_only():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m and (m.startswith("trading_ai.risk") or m.startswith("trading_ai.core") or "sqlalchemy" in m)
                   for m in mods)

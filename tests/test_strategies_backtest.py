from __future__ import annotations

import numpy as np
import pytest

from tests.conftest import synthetic_candles
from trading_ai.backtest.engine import BacktestParams, run_backtest
from trading_ai.backtest.walkforward import compare
from trading_ai.risk.limits import RiskLimits
from trading_ai.strategies import STRATEGIES, build_strategy, params_hash

BP = BacktestParams(10_000, 26, 2, 0.02, 525_600 / 5)


def test_all_strategies_default_params_valid() -> None:
    for name, cls in STRATEGIES.items():
        assert build_strategy(name, cls.default_params()).params


def test_param_bounds_enforced() -> None:
    with pytest.raises(ValueError):
        build_strategy("trend_following", {"fast_ema": 1000})
    with pytest.raises(ValueError):
        build_strategy("trend_following", {"fast_ema": 50, "slow_ema": 40})
    with pytest.raises(ValueError):
        build_strategy("trend_following", {"unknown": 1})


def test_params_hash_stable() -> None:
    a = params_hash("x", {"a": 1, "b": 2})
    assert a == params_hash("x", {"b": 2, "a": 1})
    assert a != params_hash("x", {"a": 1, "b": 3})


@pytest.mark.parametrize("name", sorted(STRATEGIES))
def test_weights_bounded_and_no_lookahead(name: str) -> None:
    c = synthetic_candles(800)
    s = build_strategy(name, None)
    w = s.target_weights(c, BP.bars_per_year)
    assert w.shape == (800,)
    assert np.all((w >= 0) & (w <= 1))
    assert np.all(w[: s.warmup_bars] == 0)
    # no look-ahead: weights for the first 600 bars do not change when future bars are added
    w_short = s.target_weights(c.slice(600), BP.bars_per_year)
    np.testing.assert_allclose(w[:600], w_short)


def test_backtest_runs_and_respects_caps(limits: RiskLimits) -> None:
    c = {
        "BTC/USD": synthetic_candles(1500, seed=1),
        "ETH/USD": synthetic_candles(1500, seed=2, start_price=3000),
    }
    strat = build_strategy("trend_following", {"max_weight": 1.0, "target_ann_vol": 1.5})
    res = run_backtest(strat, c, limits, BP, start=strat.warmup_bars)
    assert res.equity[0] == 10_000
    assert np.all(res.equity > 0)
    assert res.n_trades > 0
    assert res.metrics["fees"] > 0
    assert 0 <= res.metrics["max_drawdown"] < 1


def test_flat_strategy_keeps_cash(limits: RiskLimits) -> None:
    c = {"BTC/USD": synthetic_candles(400)}
    strat = build_strategy("mean_reversion", {"entry_rsi": 10, "exit_rsi": 45, "trend_ema": 500})
    res = run_backtest(strat, c, limits, BP)
    assert res.n_trades == 0
    assert res.equity[-1] == pytest.approx(10_000)


def test_walk_forward_identical_strategy_not_accepted(limits: RiskLimits) -> None:
    c = {"BTC/USD": synthetic_candles(2000, seed=3)}
    s = build_strategy("trend_following", None)
    cmp_ = compare(
        s,
        s,
        c,
        limits,
        BP,
        folds=3,
        min_sharpe_improvement=0.1,
        max_drawdown_tolerance=1.1,
        min_trades=1,
    )
    assert not cmp_.accepted  # equal performance never counts as an improvement
    assert len(cmp_.folds) == 3


def test_walk_forward_needs_history(limits: RiskLimits) -> None:
    c = {"BTC/USD": synthetic_candles(100)}
    s = build_strategy("trend_following", None)
    cmp_ = compare(
        s,
        s,
        c,
        limits,
        BP,
        folds=3,
        min_sharpe_improvement=0.1,
        max_drawdown_tolerance=1.1,
        min_trades=1,
    )
    assert not cmp_.accepted and "not enough history" in cmp_.reasons[0]


def test_profit_factor_and_expectancy_after_fees() -> None:
    from trading_ai.evaluation.metrics import compute_metrics

    eq = np.array([100.0, 101.0, 100.5, 102.0])
    m = compute_metrics(eq, 365.0, [30.0, -10.0, 20.0, -20.0])
    assert m["profit_factor"] == pytest.approx(50.0 / 30.0)
    assert m["expectancy"] == pytest.approx(5.0)
    assert m["win_rate"] == pytest.approx(0.5)
    only_wins = compute_metrics(eq, 365.0, [5.0, 7.0])
    assert only_wins["profit_factor"] is None and only_wins["expectancy"] == pytest.approx(6.0)
    none = compute_metrics(eq, 365.0, [])
    assert none["profit_factor"] is None and none["expectancy"] is None


def test_lab_summary_reports_expectancy_as_share_of_the_account() -> None:
    from trading_ai.backtest.engine import BacktestResult
    from trading_ai.evaluation.metrics import compute_metrics
    from trading_ai.lab.sim import START_CASH, summary

    eq = np.array([START_CASH, START_CASH * 1.01])
    pnls = [150.0, -50.0]
    res = BacktestResult(eq, np.array([0.0, 1.0]), 4, 8.0, pnls, compute_metrics(eq, 365.0, pnls, 8.0, 4))
    out = summary(res)
    assert out["profit_factor"] == pytest.approx(3.0)
    assert out["expectancy"] == pytest.approx(50.0 / START_CASH)

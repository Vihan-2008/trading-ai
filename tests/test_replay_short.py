"""Replay of short setups after costs and borrowing (no look-ahead, same chart() as the live scanner)."""

from __future__ import annotations

import numpy as np

from trading_ai.evaluation.replay import replay
from trading_ai.modes.config import TradingConfig
from trading_ai.strategies.base import Candles


def _bounce_then_fall(n_dn: int = 250, n_up: int = 8, n_fall: int = 40, seed: int = 1) -> Candles:
    """Downtrend, a shallow bounce (the short setup), then the fall resumes."""
    rng = np.random.default_rng(seed)
    r = np.r_[np.full(n_dn, -0.002), np.full(n_up, 0.003), np.full(n_fall, -0.004)]
    r = r + rng.normal(0, 0.0015, len(r))
    close = 50_000 * np.exp(np.cumsum(r))
    op = np.r_[50_000, close[:-1]]
    hi, lo = np.maximum(op, close) * 1.002, np.minimum(op, close) * 0.998
    ts = 1_700_000_000 + np.arange(len(close)) * 3600.0
    return Candles(ts, op, hi, lo, close, np.full(len(close), 10.0))


CFG = TradingConfig(symbols=["X"])


def test_short_trades_only_when_short_limits_are_given():
    c = _bounce_then_fall()
    assert replay("X", c, CFG, fee_bps=10, slip_bps=2).only("short").trades == []
    res = replay("X", c, CFG, fee_bps=10, slip_bps=2, short={"borrow_bps_per_year": 0.0})
    shorts = res.only("short").trades
    assert shorts and all(t.direction == "short" for t in shorts)
    assert any(t.reason == "target" and t.net > 0 for t in shorts)  # the fall resumed: the short paid


def test_borrowing_and_open_fee_reduce_a_shorts_net_return():
    c = _bounce_then_fall()
    free = replay("X", c, CFG, fee_bps=10, slip_bps=2, short={"borrow_bps_per_year": 0.0}).only("short").trades
    dear = replay("X", c, CFG, fee_bps=10, slip_bps=2,
                  short={"borrow_bps_per_year": 50_000.0, "open_fee_bps": 20.0}).only("short").trades
    assert free and dear and free[0].entry_ts == dear[0].entry_ts
    assert dear[0].net < free[0].net
    assert free[0].gross == dear[0].gross  # costs never change the price move itself

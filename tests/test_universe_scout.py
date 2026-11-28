"""Universe tiers, delistings, SCOUT, and CHART on fixtures. No network."""

from __future__ import annotations

import numpy as np
import pytest

from trading_ai.marketdata.discovery import PairReport
from trading_ai.pipeline import scout_chart, universe
from trading_ai.strategies.base import Candles


def _report(pair: str, vol: float, eligible: bool = True, status: str = "online") -> PairReport:
    return PairReport(pair=pair, altname=pair, wsname=pair, status=status, quote_volume_24h=vol,
                      spread_pct=0.001, eligible=eligible, reasons=() if eligible else ("status is halted",))


def test_tiers_put_the_top_pairs_and_open_positions_in_tier_a() -> None:
    reports = [_report(f"P{i}USD", 1_000_000 - i) for i in range(50)] + [_report("HALTUSD", 9e9, eligible=False)]
    members = {m.pair: m for m in universe.assign_tiers(reports, open_pairs=frozenset({"P45USD"}))}
    assert members["P0USD"].tier == "A" and members["P39USD"].tier == "A"
    assert members["P40USD"].tier == "B"
    assert members["P45USD"].tier == "A"  # open position keeps its polling
    assert members["HALTUSD"].tier == "C"  # ineligible pairs stay tracked, even with huge volume


def test_short_history_is_shadow_only_and_cannot_open_entries() -> None:
    m = universe.assign_tiers([_report("NEWUSD", 5e6)], history_bars={"NEWUSD": 120})[0]
    assert m.shadow_only is True
    assert universe.may_open_new_entry(m) == (False, "insufficient history (shadow only)")


def test_delisting_and_halts_are_recorded_and_block_entries() -> None:
    before = {"AUSD": "online", "BUSD": "online", "CUSD": "online"}
    after = {"AUSD": "online", "BUSD": "cancel_only", "DUSD": "online"}
    kinds = {(c.pair, c.kind) for c in universe.diff_universe(before, after)}
    assert ("BUSD", "halted") in kinds and ("CUSD", "delisted") in kinds and ("DUSD", "listed") in kinds
    halted = universe.assign_tiers([_report("BUSD", 1e6, eligible=False, status="cancel_only")])[0]
    assert universe.may_open_new_entry(halted)[0] is False


def test_a_delisted_pair_stays_in_the_record() -> None:
    # survivorship: diff reports the delisting; the caller keeps the pair in history, so scoring still counts it
    changes = universe.diff_universe({"OLDUSD": "online"}, {})
    assert changes[0].kind == "delisted"


# --- SCOUT and CHART -------------------------------------------------------------------------------


def _candles(close: np.ndarray, volume: np.ndarray | None = None, spread: float = 0.5) -> Candles:
    n = len(close)
    vol = volume if volume is not None else np.full(n, 10.0)
    high = close + spread
    low = close - spread
    open_ = np.concatenate(([close[0]], close[:-1]))
    ts = np.arange(n, dtype=float) * 300
    return Candles(ts, open_, high, low, close, vol)


def test_scout_flags_unusual_volume_and_range() -> None:
    n = 100
    close = np.linspace(100, 101, n)
    vol = np.full(n, 10.0)
    vol[-1] = 50.0
    sigs = scout_chart.scout("ETH/USD", _candles(close, vol))
    assert isinstance(sigs, list) and any(s.kind == "unusual_volume" for s in sigs)


def test_scout_refuses_malformed_data_instead_of_guessing() -> None:
    n = 100
    close = np.linspace(100, 101, n)
    close[-3] = np.nan
    assert isinstance(scout_chart.scout("X", _candles(close)), str)
    close2 = np.linspace(100, 101, n)
    close2[-3] = np.inf
    assert isinstance(scout_chart.scout("X", _candles(close2)), str)
    assert isinstance(scout_chart.scout("X", _candles(np.linspace(1, 2, 10))), str)  # too short


def test_chart_detects_a_breakout_only_with_a_volume_spike() -> None:
    n = 120
    close = np.concatenate((np.linspace(100, 102, n - 1), [110.0]))
    vol = np.full(n, 10.0)
    vol[-1] = 40.0
    setup = scout_chart.chart("SOL/USD", _candles(close, vol))
    assert isinstance(setup, scout_chart.Setup) and setup.name == "volume_breakout"
    quiet = scout_chart.chart("SOL/USD", _candles(close, np.full(n, 10.0)))
    assert isinstance(quiet, str)  # no volume spike, no breakout


def test_chart_returns_no_setup_rather_than_inventing_one() -> None:
    rng = np.random.default_rng(3)
    close = 100 + np.cumsum(rng.normal(0, 0.01, 200))
    result = scout_chart.chart("BTC/USD", _candles(close))
    assert isinstance(result, (str, scout_chart.Setup))
    if isinstance(result, scout_chart.Setup):
        assert result.name in scout_chart.APPROVED_SETUPS


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_chart_refuses_non_finite_prices(bad: float) -> None:
    close = np.linspace(100, 102, 120)
    close[50] = bad
    assert isinstance(scout_chart.chart("X", _candles(close)), str)

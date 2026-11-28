"""Portfolio agent: exposure warnings are read-only and fire before a hard limit is hit."""

from __future__ import annotations

from trading_ai.agents.portfolio import ExposureLimits, exposure_report

SYM = "BTC/USD"
LIM = ExposureLimits(max_position_pct=0.25, max_gross_exposure_pct=0.50, max_drawdown_pct=0.15)


def test_near_position_limit_warns() -> None:
    # 22% of equity against a 25% cap: past the 80% warning line (20%).
    rep = exposure_report(
        cash=7_800.0,
        qty={SYM: 0.1},
        prices={SYM: 22_000.0},
        peak_equity=10_000.0,
        lim=LIM,
    )
    assert rep.largest == SYM
    assert any("BTC/USD is 22%" in w for w in rep.warnings)


def test_within_limits_has_no_warnings() -> None:
    rep = exposure_report(
        cash=9_000.0,
        qty={SYM: 0.02},
        prices={SYM: 50_000.0},
        peak_equity=10_000.0,
        lim=LIM,
    )
    assert rep.warnings == []


def test_drawdown_warning_before_kill_switch() -> None:
    # 13% below peak against the 15% kill switch: past the 80% line (12%).
    rep = exposure_report(cash=8_700.0, qty={}, prices={}, peak_equity=10_000.0, lim=LIM)
    assert any(w.startswith("drawdown") for w in rep.warnings)


def test_no_equity_is_reported_not_divided() -> None:
    rep = exposure_report(cash=0.0, qty={}, prices={}, peak_equity=0.0, lim=LIM)
    assert rep.warnings == ["no equity"]
    assert rep.weights == {}

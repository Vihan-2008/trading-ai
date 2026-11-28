"""Fee tier lookup: boundaries are inclusive, the table is dated, and simulated volume drives the tier."""

from __future__ import annotations

import sqlite3

import pytest

from trading_ai.pipeline import fees


@pytest.fixture
def sched() -> fees.FeeSchedule:
    return fees.load_schedule()


@pytest.mark.parametrize(("volume", "taker"), [
    (0, 0.0080), (2499.99, 0.0080), (2500, 0.0060), (9999.99, 0.0060), (10000, 0.0038),
    (24999.99, 0.0038), (25000, 0.0035), (49999.99, 0.0035), (50000, 0.0030), (99999.99, 0.0030),
    (100000, 0.0025), (249999.99, 0.0025), (250000, 0.0022), (499999.99, 0.0022), (500000, 0.0020),
    (999999.99, 0.0020), (1000000, 0.0018), (5_000_000, 0.0018),
])
def test_tier_boundaries_are_inclusive(sched: fees.FeeSchedule, volume: float, taker: float) -> None:
    assert sched.tier_for(volume).taker == taker


def test_schedule_is_dated_and_marks_sources(sched: fees.FeeSchedule) -> None:
    assert sched.schedule_date == "2026-11-09"
    assert sched.tiers[0].source.startswith("verified")
    assert all("unverified" in t.source for t in sched.tiers[1:])


def test_nan_and_negative_volume_fall_back_to_tier1(sched: fees.FeeSchedule) -> None:
    assert sched.tier_for(float("nan")).name == "tier1"
    assert sched.tier_for(-5).name == "tier1"


def test_simulated_volume_uses_only_the_last_30_days(tmp_path) -> None:  # type: ignore[no-untyped-def]
    now = 1_800_000_000.0
    path = tmp_path / "t.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE fills (id INTEGER PRIMARY KEY, ts REAL, notional REAL)")
    conn.executemany("INSERT INTO fills (ts, notional) VALUES (?, ?)", [
        (now - 86400, 1000.0), (now - 29 * 86400, 2000.0), (now - 31 * 86400, 999999.0)])
    conn.commit()
    assert fees.simulated_30d_volume_usd(conn, now) == pytest.approx(3000.0)
    conn.close()


def test_unsorted_schedule_is_refused(tmp_path) -> None:  # type: ignore[no-untyped-def]
    bad = tmp_path / "f.yaml"
    bad.write_text('schedule_date: "x"\ntiers:\n  - {name: a, min_30d_volume_usd: 0, taker: 0.01, source: s}\n'
                   '  - {name: b, min_30d_volume_usd: 500, taker: 0.02, source: s}\n'
                   '  - {name: c, min_30d_volume_usd: 100, taker: 0.02, source: s}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        fees.load_schedule(bad)

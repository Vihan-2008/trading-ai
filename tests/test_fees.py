"""Paper execution fees must match the dated Kraken Tier 1 taker rate, and must never be lower than it."""

from __future__ import annotations

from pathlib import Path

from trading_ai.core.config import load_app_config
from trading_ai.pipeline import fees

ROOT = Path(__file__).resolve().parents[1]


def test_paper_taker_fee_matches_the_dated_tier1_taker_rate() -> None:
    sched = fees.load_schedule()
    tier1 = sched.tiers[0]
    assert tier1.name == "tier1" and tier1.taker == 0.0080 and sched.schedule_date == "2026-11-09"
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    assert cfg.execution.taker_fee_bps == round(tier1.taker * 10_000)  # 80 bps, not the stale 26


def test_paper_fee_is_never_lowered_below_tier1() -> None:
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    assert cfg.execution.taker_fee_bps >= 80


def test_only_tier1_is_verified_and_the_rest_are_marked_user_supplied() -> None:
    sched = fees.load_schedule()
    assert sched.tiers[0].source.startswith("verified")
    assert all("user-supplied" in t.source and "unverified" in t.source for t in sched.tiers[1:])

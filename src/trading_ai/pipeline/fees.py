"""Kraken taker fee tier lookup for simulated market fills, from config/kraken_fee_schedule.yaml.

Tier = the highest tier whose minimum is at or below the simulated trailing 30-day spot volume in USD (inclusive).
The volume comes from the live fills table (read-only), so the simulated fee follows the simulated volume.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import yaml

SCHEDULE_NAME = "kraken_fee_schedule.yaml"
# Source-tree location, used only when APP_CONFIG_PATH is not set (tests, local runs). In the container the package
# is installed under site-packages, so the schedule is found next to APP_CONFIG_PATH (/app/config) instead.
SCHEDULE_PATH = Path(__file__).resolve().parents[3] / "config" / SCHEDULE_NAME


def default_schedule_path() -> Path:
    app_cfg = os.environ.get("APP_CONFIG_PATH")
    return Path(app_cfg).parent / SCHEDULE_NAME if app_cfg else SCHEDULE_PATH
WINDOW_S = 30 * 86400


@dataclass(frozen=True)
class FeeTier:
    name: str
    min_30d_volume_usd: float
    taker: float
    source: str


@dataclass(frozen=True)
class FeeSchedule:
    schedule_date: str
    tiers: tuple[FeeTier, ...]

    def tier_for(self, volume_30d_usd: float) -> FeeTier:
        if volume_30d_usd != volume_30d_usd or volume_30d_usd < 0:  # NaN or negative: treat as no volume
            volume_30d_usd = 0.0
        chosen = self.tiers[0]
        for tier in self.tiers:
            if volume_30d_usd >= tier.min_30d_volume_usd:
                chosen = tier
        return chosen


def load_schedule(path: Path | None = None) -> FeeSchedule:
    data = yaml.safe_load((path or default_schedule_path()).read_text(encoding="utf-8"))
    tiers = tuple(
        FeeTier(str(t["name"]), float(t["min_30d_volume_usd"]), float(t["taker"]), str(t["source"]))
        for t in data["tiers"]
    )
    mins = [t.min_30d_volume_usd for t in tiers]
    if mins != sorted(mins) or mins[0] != 0:
        raise ValueError("fee tiers must start at 0 and be in ascending order")
    return FeeSchedule(str(data["schedule_date"]), tiers)


def simulated_30d_volume_usd(conn: sqlite3.Connection, now: float) -> float:
    """Sum of simulated fill notional in the last 30 days, from the live fills table (read-only)."""
    row = conn.execute("SELECT COALESCE(SUM(notional), 0) FROM fills WHERE ts >= ?", (now - WINDOW_S,)).fetchone()
    return float(row[0])

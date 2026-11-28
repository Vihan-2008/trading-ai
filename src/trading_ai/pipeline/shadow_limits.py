"""Loader for the SHADOW risk configuration (config/shadow_risk_limits.yaml).

Strict: unknown keys are refused, and every cap must stay within the approved ceilings. It never reads or writes the
live risk file. The file's SHA-256 is recorded with every shadow decision so the configuration in use can be audited.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from trading_ai.pipeline import risk_manager as rm

ALLOWED_KEYS = frozenset({
    "allowed_symbols", "max_position_pct", "max_position_other_pct", "max_gross_exposure_pct", "max_sector_pct",
    "max_cluster_pct", "max_open_positions", "max_new_entries_per_day", "max_risk_per_trade_pct",
    "max_order_notional", "min_order_notional", "depth_share",
})


@dataclass(frozen=True)
class ShadowLimits:
    caps: rm.Caps
    allowed_symbols: tuple[str, ...]  # empty = every eligible pair
    digest: str


def load_shadow_limits(path: str | Path) -> ShadowLimits:
    raw_bytes = Path(path).read_bytes()
    data: Any = yaml.safe_load(raw_bytes) or {}
    if not isinstance(data, dict):
        raise ValueError("shadow limits must be a mapping")
    unknown = set(data) - ALLOWED_KEYS
    if unknown:
        raise ValueError(f"unknown shadow limit keys: {sorted(unknown)}")
    symbols = data.get("allowed_symbols", [])
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        raise ValueError("allowed_symbols must be a list of strings")
    caps = rm.Caps(
        risk_per_trade=float(data["max_risk_per_trade_pct"]),
        max_position_majors=float(data["max_position_pct"]),
        max_position_other=float(data["max_position_other_pct"]),
        max_gross=float(data["max_gross_exposure_pct"]),
        sector_cap=float(data["max_sector_pct"]),
        cluster_cap=float(data["max_cluster_pct"]),
        max_open_positions=int(data["max_open_positions"]),
        max_new_entries_per_day=int(data["max_new_entries_per_day"]),
        max_order_notional=float(data["max_order_notional"]),
        min_order_notional=float(data["min_order_notional"]),
        depth_share=float(data["depth_share"]),
    )
    return ShadowLimits(caps=caps, allowed_symbols=tuple(symbols), digest=hashlib.sha256(raw_bytes).hexdigest())

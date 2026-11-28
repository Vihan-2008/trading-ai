"""RISK MANAGER: deterministic sizing and caps. No AI imports (enforced by tests).

It can reject. It can never loosen a limit: every cap is an input, and the output is the smallest of them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Caps:
    risk_per_trade: float = 0.005  # 0.5% of equity
    max_position_majors: float = 0.25  # BTC/ETH (existing)
    max_position_other: float = 0.05  # other coins (proposal, pending your review; not in the limits config)
    max_gross: float = 0.50  # existing; NOT loosened
    sector_cap: float = 0.20
    cluster_cap: float = 0.20
    max_open_positions: int = 10
    max_new_entries_per_day: int = 5
    max_order_notional: float = 1500.0  # existing
    min_order_notional: float = 20.0  # existing
    depth_share: float = 0.10  # proposal

    def __post_init__(self) -> None:
        if not 0 < self.risk_per_trade <= 0.005:
            raise ValueError("risk_per_trade may not exceed the approved 0.5%")
        if not 0 < self.max_gross <= 0.50:
            raise ValueError("max_gross may not exceed the current 50% (no loosening)")


@dataclass(frozen=True)
class Plan:
    symbol: str
    entry: float
    stop: float
    target: float
    sector: str  # "unknown" is its own capped bucket
    cluster: str
    cost_per_unit: float  # estimated round-trip cost per unit


@dataclass(frozen=True)
class Portfolio:
    equity: float
    cash: float
    gross_exposure: float  # current, as a fraction of equity
    positions: int
    sector_exposure: dict[str, float] = field(default_factory=dict)
    cluster_exposure: dict[str, float] = field(default_factory=dict)
    entries_today: int = 0
    symbol_exposure: float = 0.0  # current exposure to this symbol, as a fraction of equity


@dataclass(frozen=True)
class Decision:
    approved: bool
    notional: float
    binding: str  # the limit that set the size, or the reason for rejection
    reasons: tuple[str, ...]


def size(plan: Plan, pf: Portfolio, caps: Caps, depth_usd_top10: float) -> Decision:
    """Return the approved notional and the limit that bound it. Rejections are explicit."""
    for name, value in (("entry", plan.entry), ("stop", plan.stop), ("target", plan.target)):
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            return Decision(False, 0.0, "invalid price", (f"{name} is not a finite positive number",))
    if not math.isfinite(pf.equity) or pf.equity <= 0:
        return Decision(False, 0.0, "no equity", ())
    if plan.stop >= plan.entry:
        return Decision(False, 0.0, "long-only: stop must be below entry", ())
    if pf.positions >= caps.max_open_positions:
        return Decision(False, 0.0, "max open positions", ())
    if pf.entries_today >= caps.max_new_entries_per_day:
        return Decision(False, 0.0, "daily new-entry limit", ())

    risk_per_unit = plan.entry - plan.stop + plan.cost_per_unit
    if risk_per_unit <= 0:
        return Decision(False, 0.0, "non-positive risk", ())
    qty_by_risk = (caps.risk_per_trade * pf.equity) / risk_per_unit
    candidates: dict[str, float] = {"risk_per_trade": qty_by_risk * plan.entry}

    majors = plan.symbol in ("BTC/USD", "ETH/USD")
    pos_cap = caps.max_position_majors if majors else caps.max_position_other
    candidates["position_cap"] = max(0.0, pos_cap * pf.equity - pf.symbol_exposure * pf.equity)
    candidates["gross_cap"] = max(0.0, caps.max_gross * pf.equity - pf.gross_exposure * pf.equity)
    sector_now = pf.sector_exposure.get(plan.sector, 0.0)
    candidates["sector_cap"] = max(0.0, caps.sector_cap * pf.equity - sector_now * pf.equity)
    cluster_now = pf.cluster_exposure.get(plan.cluster, 0.0)
    candidates["cluster_cap"] = max(0.0, caps.cluster_cap * pf.equity - cluster_now * pf.equity)
    candidates["cash"] = max(0.0, pf.cash * 0.995)
    candidates["max_order_notional"] = caps.max_order_notional
    candidates["depth_share"] = caps.depth_share * max(0.0, depth_usd_top10)

    binding, notional = min(candidates.items(), key=lambda kv: kv[1])
    if notional < caps.min_order_notional:
        return Decision(False, 0.0, binding, (f"notional {notional:.2f} below minimum {caps.min_order_notional}",))
    return Decision(True, round(notional, 2), binding, ())

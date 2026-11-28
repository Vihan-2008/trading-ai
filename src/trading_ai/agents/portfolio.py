"""Portfolio agent: read-only exposure monitor. It reports; it never trades.

It warns when exposure nears a hard limit, so a human sees it before the risk engine has to
refuse anything. Warnings show on the dashboard only.

This module must not import `trading_ai.risk` (enforced by tests/test_safety.py), so the limits
it needs are passed in as plain numbers.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Account, MarketSnapshot, Position

NEAR_LIMIT = 0.8  # warn once a metric reaches 80% of its limit


@dataclass(frozen=True)
class ExposureLimits:
    max_position_pct: float
    max_gross_exposure_pct: float
    max_drawdown_pct: float


@dataclass(frozen=True)
class ExposureReport:
    equity: float
    gross_pct: float
    weights: dict[str, float]
    warnings: list[str] = field(default_factory=list)

    @property
    def largest(self) -> str | None:
        if not self.weights:
            return None
        return max(self.weights, key=lambda sym: self.weights[sym])


def exposure_report(
    cash: float,
    qty: dict[str, float],
    prices: dict[str, float],
    peak_equity: float,
    lim: ExposureLimits,
) -> ExposureReport:
    """Pure: compare current exposure against the hard limits."""
    invested = {s: q * prices.get(s, 0.0) for s, q in qty.items() if q > 0}
    equity = cash + sum(invested.values())
    if equity <= 0:
        return ExposureReport(equity=0.0, gross_pct=0.0, weights={}, warnings=["no equity"])

    weights = {s: v / equity for s, v in invested.items()}
    gross = sum(weights.values())
    warnings: list[str] = []
    for sym, w in sorted(weights.items()):
        if w >= NEAR_LIMIT * lim.max_position_pct:
            warnings.append(f"{sym} is {w:.0%} of equity (limit {lim.max_position_pct:.0%})")
    if gross >= NEAR_LIMIT * lim.max_gross_exposure_pct:
        warnings.append(f"invested {gross:.0%} of equity (limit {lim.max_gross_exposure_pct:.0%})")
    if peak_equity > 0:
        dd = max(0.0, 1 - equity / peak_equity)
        if dd >= NEAR_LIMIT * lim.max_drawdown_pct:
            warnings.append(f"drawdown {dd:.1%} from peak (kill switch at {lim.max_drawdown_pct:.0%})")
    return ExposureReport(equity=equity, gross_pct=gross, weights=weights, warnings=warnings)


async def check(sf: SessionFactory, lim: ExposureLimits) -> ExposureReport | None:
    """Read positions and marks from the database and report exposure."""
    async with sf() as s:
        acct = await s.get(Account, 1)
        if acct is None:
            return None
        positions = [p for p in (await s.execute(select(Position))).scalars() if p.qty > 0]
        snaps = {m.symbol: m for m in (await s.execute(select(MarketSnapshot))).scalars()}
    prices = {
        p.symbol: (snaps[p.symbol].bid + snaps[p.symbol].ask) / 2
        for p in positions
        if p.symbol in snaps
    }
    return exposure_report(
        acct.cash,
        {p.symbol: p.qty for p in positions},
        prices,
        acct.peak_equity,
        lim,
    )

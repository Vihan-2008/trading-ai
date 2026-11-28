"""The readiness report for a live book: evidence for the human, printed before any arming.

It is not a security boundary (its paper inputs come from the main database). Thresholds are the proposed defaults
in docs/LIVE_TRADING_DESIGN.md, section 5.3; the owner may change them here, in a reviewed commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.models import BookSnapshot, PaperFill

DAY = 86400.0


@dataclass(frozen=True)
class Gate:
    paper_days: float
    round_trips: int
    min_profit_factor: float | None  # None: profit is not a criterion (investing holds the market)
    max_drawdown: float | None
    shadow_days: float
    shadow_orders: int


TRADING_GATE = Gate(paper_days=60, round_trips=30, min_profit_factor=1.2, max_drawdown=0.10, shadow_days=30,
                    shadow_orders=20)
INVESTING_GATE = Gate(paper_days=90, round_trips=0, min_profit_factor=None, max_drawdown=None, shadow_days=30,
                      shadow_orders=0)


def _check(name: str, need: str, have: str, ok: bool) -> dict[str, Any]:
    return {"name": name, "need": need, "have": have, "pass": bool(ok)}


async def paper_evidence(s: AsyncSession, source_book: str) -> dict[str, Any]:
    first = (await s.execute(select(func.min(BookSnapshot.ts)).where(BookSnapshot.book_id == source_book))).scalar()
    closes = [float(r) for r in (await s.execute(select(PaperFill.realized_pnl).where(
        PaperFill.book_id == source_book, PaperFill.side == "sell",
        or_(PaperFill.effect == "close", PaperFill.effect.is_(None))))).scalars()]
    snaps = list((await s.execute(select(BookSnapshot.equity, BookSnapshot.net_contributed).where(
        BookSnapshot.book_id == source_book).order_by(BookSnapshot.ts))).all())
    wins, losses = sum(p for p in closes if p > 0), -sum(p for p in closes if p < 0)
    # Drawdown of results only: cash added or taken out is removed from the equity curve first.
    dd, peak, peak_eq = 0.0, None, 0.0
    for eq, contributed in snaps:
        x = float(eq) - float(contributed)
        if peak is None or x > peak:
            peak, peak_eq = x, float(eq)
        elif peak_eq > 0:
            dd = max(dd, (peak - x) / peak_eq)
    return {"first_ts": first, "round_trips": len(closes), "net": sum(closes),
            "profit_factor": (wins / losses) if losses > 1e-12 else None, "max_drawdown": dd}


def readiness(mode: str, paper: dict[str, Any], shadow: dict[str, Any], now: float) -> dict[str, Any]:
    """Step "shadow -> approve" (the only next step a Phase 1 build can report)."""
    g = TRADING_GATE if mode == "trading" else INVESTING_GATE
    days = (now - paper["first_ts"]) / DAY if paper.get("first_ts") else 0.0
    sdays = (now - shadow["first_shadow_at"]) / DAY if shadow.get("first_shadow_at") else 0.0
    checks = [_check("Paper trading history", f"{g.paper_days:.0f} days", f"{days:.0f} days", days >= g.paper_days)]
    if g.round_trips:
        checks.append(_check("Completed paper trades", str(g.round_trips), str(paper["round_trips"]),
                             paper["round_trips"] >= g.round_trips))
    if g.min_profit_factor is not None:
        pf = paper.get("profit_factor")
        checks.append(_check("Paper result after costs", "above zero", f"{paper['net']:.2f}", paper["net"] > 0))
        checks.append(_check("Profit factor", f"at least {g.min_profit_factor}", "—" if pf is None else f"{pf:.2f}",
                             pf is not None and pf >= g.min_profit_factor))
    if g.max_drawdown is not None:
        checks.append(_check("Largest fall from a peak", f"at most {g.max_drawdown:.0%}",
                             f"{paper['max_drawdown']:.1%}", paper["max_drawdown"] <= g.max_drawdown))
    checks.append(_check("Shadow history", f"{g.shadow_days:.0f} days", f"{sdays:.0f} days", sdays >= g.shadow_days))
    if g.shadow_orders:
        checks.append(_check("Shadow orders", str(g.shadow_orders), str(shadow["shadow_orders"]),
                             shadow["shadow_orders"] >= g.shadow_orders))
    return {"step": "shadow -> approve", "ready": all(c["pass"] for c in checks), "checks": checks}

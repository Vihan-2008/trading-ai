"""Why a short-term trading book did (or did not) trade: a read-only summary of its recent scans and decisions.

Built from what actually ran: the scan tally (bars checked, no pattern, stale prices, book-level blocks) and the
decisions the desk stored (the cost gate, the trend filter, the AI desk finding no edge, low confidence, which is a
final defer that does not re-run). Every decision lands in exactly one group, so the groups add up to the total.
It changes nothing.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Decision, ModeConfig, PaperFill, ScanTally
from trading_ai.core.timeutil import now_ts
from trading_ai.desk.runner import LEAD_MIN_CONFIDENCE

GROUPS = ("traded", "cost_gate", "trend_filter", "ai_no_edge", "low_confidence", "ai_unavailable", "breaker",
          "max_positions", "stale_data", "expired", "other")
_COST = re.compile(r"target move ([\d.]+)% is below ([\d.]+)x the round-trip cost \(([\d.]+)%\)")


def reason_code(status: str, final: dict[str, Any] | None, degraded: list[str] | None = None) -> str:
    """One group per decision, from the fields the desk stores (server side; the browser never parses reasons)."""
    final = final or {}
    text = str(final.get("reason") or final.get("rationale") or "")
    if status == "executed":
        return "traded"
    if status == "expired":
        return "expired"
    if status == "failed":
        return "other"
    if any("lead unavailable" in str(x) for x in degraded or []) or "unavailable" in text:
        return "ai_unavailable"
    if status == "deferred":
        return "low_confidence"
    if "round-trip cost" in text or "no edge after fees" in text:
        return "cost_gate"
    if "trend filter" in text:
        return "trend_filter"
    if "circuit breaker" in text:
        return "breaker"
    if "max open positions" in text:
        return "max_positions"
    if "stale" in text or "too old" in text:
        return "stale_data"
    if "strategist did not propose" in text or final.get("action") == "skip":
        return "ai_no_edge"
    return "other"


def summarize(rows: list[Decision]) -> dict[str, Any]:
    groups: Counter[str] = Counter()
    setups: Counter[str] = Counter()
    moves: list[float] = []
    fees: list[float] = []
    ratios: list[float] = []
    costs: list[float] = []
    for d in rows:
        groups[reason_code(d.status, d.final, d.degraded)] += 1
        trig = d.trigger or {}
        setups[str(trig.get("setup") or "other")] += 1
        if isinstance(trig.get("fee_rate"), (int, float)):
            fees.append(float(trig["fee_rate"]))
        m = _COST.search(str((d.final or {}).get("reason") or ""))
        if m:  # the numbers the decision was actually judged with
            moves.append(float(m.group(1)))
            ratios.append(float(m.group(2)))
            costs.append(float(m.group(3)))
    skipped = [g for g in GROUPS if g != "traded" and groups[g]]
    dominant = max(skipped, key=lambda g: groups[g]) if skipped else None
    return {
        "decisions": len(rows), "taken": groups["traded"], "groups": {g: groups[g] for g in GROUPS},
        "setups": dict(setups), "dominant": dominant,
        "round_trip_pct": round(statistics.median(costs), 2) if costs
        else round(2 * 100 * statistics.median(fees), 2) if fees else None,
        "ratio_seen": statistics.median(ratios) if ratios else None,
        "median_target_pct": round(statistics.median(moves), 2) if moves else None,
    }


def build_why_router(sf: SessionFactory) -> APIRouter:
    r = APIRouter(prefix="/api/v2/books")

    @r.get("/{book_id}/why")
    async def why(book_id: str, days: int = Query(14, ge=1, le=90)) -> dict[str, Any]:
        mode, _, market = book_id.partition(":")
        if mode != "trading" or market not in ("crypto", "us", "in"):
            raise HTTPException(404, "only short-term trading books have this summary")
        now = now_ts()
        since = now - days * 86400
        async with sf() as s:
            rows = list((await s.execute(select(Decision).where(
                Decision.book_id == book_id, Decision.kind == "trade_entry", Decision.created_at >= since))).scalars())
            cfg = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == book_id)
                                   .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
            c = (cfg.config if cfg else {}) or {}
            tallies = list((await s.execute(select(ScanTally).where(ScanTally.book_id == book_id))).scalars())
            last = (await s.execute(select(func.max(Decision.created_at)).where(
                Decision.book_id == book_id, Decision.kind == "trade_entry"))).scalar()
            closing = (PaperFill.effect == "close") | (PaperFill.effect.is_(None) & (PaperFill.side == "sell"))
            closes = list((await s.execute(select(PaperFill.realized_pnl).where(
                PaperFill.book_id == book_id, closing, PaperFill.ts >= since))).scalars())
        out = summarize(rows)
        day0 = _day(since)
        scan: Counter[str] = Counter()
        for t in tallies:
            if t.day >= day0:
                scan.update({k: int(v) for k, v in (t.counts or {}).items()})
        ratio = out.pop("ratio_seen") or c.get("min_reward_cost_ratio")
        rt = out["round_trip_pct"]
        out.update({
            "book_id": book_id, "days": days, "now": now, "last_setup_at": last,
            "symbols": [x for x in c.get("symbols") or [] if isinstance(x, str)], "timeframe": c.get("timeframe"),
            "shorts_enabled": str(c.get("short_selling", "off")) != "off",
            "ratio": ratio, "hurdle_pct": round(ratio * rt, 2) if isinstance(ratio, (int, float)) and rt else None,
            "scan": dict(scan),
            "counted_since": min((t.first_ts for t in tallies), default=None),
            "closed": {"count": len(closes), "losses": sum(1 for x in closes if (x or 0) < 0),
                       "pnl": round(sum(x or 0.0 for x in closes), 2)},
            "confidence_floor": LEAD_MIN_CONFIDENCE,
        })
        return out

    return r


def _day(ts: float) -> str:
    import time

    return time.strftime("%Y-%m-%d", time.gmtime(ts))

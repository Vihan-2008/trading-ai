"""Builds the one-shot dashboard summary: profit, positions, trades, health, AI activity."""

from __future__ import annotations

import calendar
import time
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.models import (
    Account,
    AgentRun,
    AgentStatus,
    FillRow,
    Heartbeat,
    Incident,
    MarketSnapshot,
    PortfolioSnapshot,
    Position,
    RiskDecisionRow,
    StrategyVersion,
    SystemState,
)
from trading_ai.core.timeutil import iso, now_ts, utc_day

HEARTBEAT_STALE_S = 180
AGENTS = ("market_analyst", "sentiment", "strategy", "evaluator", "researcher", "ops")
AGENT_LABELS = {
    "market_analyst": "Market Analyst",
    "sentiment": "Sentiment",
    "strategy": "Strategy",
    "evaluator": "Evaluator",
    "researcher": "Researcher",
    "ops": "Ops",
}


def _day_start(now: float) -> float:
    return float(calendar.timegm(time.strptime(utc_day(now), "%Y-%m-%d")))


def _fmt_wait(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    if seconds < 90:
        return "1 min"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds / 3600:.1f} h"


def _agent_state(out: dict[str, Any] | None, ok: bool | None, ran: bool) -> str:
    """active | idle | off | waiting | fallback | error"""
    if not ran:
        return "waiting"
    if ok is False:
        return "error"
    o = out or {}
    status = o.get("status")
    if status in ("off", "idle", "fallback"):
        return str(status)
    if "skipped" in o:
        return "idle"
    return "active"


def _agent_summary(name: str, out: dict[str, Any] | None) -> str:
    o = out or {}
    if "skipped" in o:
        return f"Waiting: {o['skipped']}"
    if o.get("status") == "idle" and o.get("message"):
        return str(o["message"])
    if name == "market_analyst":
        how = " (AI-reviewed)" if o.get("source") == "rules+llm" else ""
        return f"{o.get('symbol')}: {str(o.get('regime', '')).replace('_', ' ')}{how}"
    if name == "sentiment":
        if o.get("status") == "off":
            return str(o.get("summary") or "Off: no AI model configured")
        if o.get("source") == "llm":
            return f"{o.get('symbol')}: score {o.get('score', 0):+.2f} · {o.get('summary', '')}"[
                :160
            ]
        return f"{o.get('symbol')}: neutral ({o.get('summary', 'AI unavailable')})"[:160]
    if name == "strategy":
        return f"{o.get('symbol')}: target {o.get('final_weight', 0):.0%} · {o.get('reason', '')}"
    if name == "evaluator":
        return "Performance report written"
    if name == "researcher":
        made = o.get("created_challengers") or []
        return f"{len(made)} new candidate(s) from {o.get('considered', 0)} ideas"
    if name == "ops":
        return f"Incident #{o.get('incident_id')}: {o.get('suggested_action', '')}"
    return ""


async def build_summary(s: AsyncSession, starting_cash_default: float) -> dict[str, Any]:
    now = now_ts()
    day0 = _day_start(now)

    acct = await s.get(Account, 1)
    snaps = {m.symbol: m for m in (await s.execute(select(MarketSnapshot))).scalars()}
    marks = {sym: (m.bid + m.ask) / 2 for sym, m in snaps.items()}
    positions = [p for p in (await s.execute(select(Position))).scalars()]

    start = acct.starting_cash if acct else starting_cash_default
    cash = acct.cash if acct else start
    pos_rows = []
    invested = 0.0
    unrealized = 0.0
    for p in positions:
        if p.qty <= 0:
            continue
        mark = marks.get(p.symbol, p.avg_price)
        val = p.qty * mark
        upnl = p.qty * (mark - p.avg_price)
        invested += val
        unrealized += upnl
        pos_rows.append(
            {
                "symbol": p.symbol,
                "qty": p.qty,
                "avg_price": p.avg_price,
                "mark": mark,
                "value": val,
                "unrealized_pnl": upnl,
                "unrealized_pct": (mark / p.avg_price - 1) * 100 if p.avg_price else 0.0,
            }
        )
    equity = cash + invested
    realized = sum(p.realized_pnl for p in positions)

    fills_all = await s.execute(
        select(
            func.count(FillRow.id),
            func.coalesce(func.sum(FillRow.fee), 0.0),
        )
    )
    n_fills, fees = fills_all.one()
    sells = list(
        (await s.execute(select(FillRow.realized_pnl).where(FillRow.side == "sell"))).scalars()
    )
    wins = [x for x in sells if x > 0]
    today_fills = (
        await s.execute(select(func.count(FillRow.id)).where(FillRow.ts >= day0))
    ).scalar() or 0

    day_start_eq = acct.day_start_equity if acct and acct.day == utc_day(now) else equity
    peak = max(acct.peak_equity, equity) if acct else equity

    # equity curve (downsample to <= 400 points)
    curve_rows = (
        await s.execute(
            select(PortfolioSnapshot.ts, PortfolioSnapshot.equity).order_by(PortfolioSnapshot.ts)
        )
    ).all()
    step = max(1, len(curve_rows) // 400)
    curve = [[r[0], r[1]] for r in curve_rows[::step]]
    if curve_rows and curve[-1][0] != curve_rows[-1][0]:
        curve.append([curve_rows[-1][0], curve_rows[-1][1]])

    recent_trades = [
        {
            "ts": f.ts,
            "ts_iso": iso(f.ts),
            "symbol": f.symbol,
            "side": f.side,
            "qty": f.qty,
            "price": f.price,
            "notional": f.notional,
            "fee": f.fee,
            "realized_pnl": f.realized_pnl,
        }
        for f in (await s.execute(select(FillRow).order_by(desc(FillRow.id)).limit(30))).scalars()
    ]
    recent_decisions = [
        {
            "ts_iso": iso(d.ts),
            "symbol": d.symbol,
            "outcome": d.outcome,
            "requested_weight": d.requested_weight,
            "approved_weight": d.approved_weight,
            "reasons": d.reasons,
        }
        for d in (
            await s.execute(select(RiskDecisionRow).order_by(desc(RiskDecisionRow.id)).limit(15))
        ).scalars()
    ]

    # flags / overall status
    flags = {st.key: st.value for st in (await s.execute(select(SystemState))).scalars()}
    ks, paused = flags.get("kill_switch") or {}, flags.get("trading_paused") or {}
    hbs = {h.service: h for h in (await s.execute(select(Heartbeat))).scalars()}
    services = []
    for name in ("supervisor", "marketdata", "risk", "orchestrator"):
        h = hbs.get(name)
        age = now - h.ts if h else None
        ok = h is not None and age is not None and age < HEARTBEAT_STALE_S and h.status == "ok"
        services.append(
            {
                "service": name,
                "ok": ok,
                "status": h.status if h else "never seen",
                "age_s": round(age, 0) if age is not None else None,
            }
        )
    all_ok = all(x["ok"] for x in services)
    if ks.get("active"):
        state, state_msg = "halted", f"Kill switch active: {ks.get('reason')}. Needs manual review."
    elif paused.get("active"):
        state, state_msg = "paused", f"Trading paused: {paused.get('reason')}"
    elif not hbs:
        state, state_msg = "offline", "No services have reported yet."
    elif not all_ok:
        down = ", ".join(str(x["service"]) for x in services if not x["ok"])
        state, state_msg = "degraded", f"Some services need attention: {down}"
    else:
        state, state_msg = "running", "All systems running normally."

    # strategy
    versions = list(
        (await s.execute(select(StrategyVersion).order_by(desc(StrategyVersion.id)))).scalars()
    )
    champ = next((v for v in versions if v.status == "champion"), None)
    candidates = [
        {
            "id": v.id,
            "strategy": v.strategy_name,
            "status": v.status,
            "params": v.params,
            "created_iso": iso(v.created_at),
        }
        for v in versions
        if v.status in ("challenger", "pending_approval")
    ]

    # Every bot's live status (idle bots included). Health: error > warning (errors seen) > ok.
    bots = []
    for b in (await s.execute(select(AgentStatus).order_by(AgentStatus.agent))).scalars():
        health = "error" if b.status == "Error" else ("warning" if b.error_count else "ok")
        bots.append(
            {
                "bot": b.agent,
                "status": b.status,
                "task": b.current_task,
                "symbol": b.symbol,
                "strategy": b.strategy,
                "last_activity_iso": iso(b.last_activity) if b.last_activity else None,
                "last_success_iso": iso(b.last_success) if b.last_success else None,
                "error_count": b.error_count,
                "last_error": b.last_error,
                "health": health,
            }
        )

    # AI agents: latest run each, status, next run + AI usage today
    orch_info = (hbs["orchestrator"].info or {}) if "orchestrator" in hbs else {}
    next_runs = orch_info.get("next_runs") or {}
    agents = []
    for name in AGENTS:
        r = (
            await s.execute(
                select(AgentRun).where(AgentRun.agent == name).order_by(desc(AgentRun.id)).limit(1)
            )
        ).scalar()
        nxt = next_runs.get(name)
        next_in = max(0.0, float(nxt) - now) if isinstance(nxt, (int, float)) else None
        agent_state = _agent_state(r.output if r else None, bool(r.ok) if r else None, r is not None)
        if r is None:
            summary = (
                f"Waiting for first scheduled run (in about {_fmt_wait(next_in)})"
                if next_in is not None
                else "Waiting for first scheduled run"
            )
        else:
            summary = _agent_summary(name, r.output)
        agents.append(
            {
                "agent": name,
                "label": AGENT_LABELS[name],
                "state": agent_state,
                "last_iso": iso(r.ts) if r else None,
                "age_s": round(now - r.ts) if r else None,
                "next_in_s": round(next_in) if next_in is not None else None,
                "used_llm": bool(r and r.used_llm),
                "ok": bool(r.ok) if r else None,
                "summary": summary,
            }
        )
    llm_row = (
        await s.execute(
            select(
                func.coalesce(func.sum(AgentRun.prompt_tokens + AgentRun.completion_tokens), 0),
                func.count(AgentRun.id),
            ).where(AgentRun.ts >= day0, AgentRun.used_llm.is_(True))
        )
    ).one()

    incidents = [
        {
            "ts_iso": iso(i.ts),
            "service": i.service,
            "severity": i.severity,
            "kind": i.kind,
            "message": i.message[:240],
            "advice": (i.analysis or {}).get("explanation"),
        }
        for i in (await s.execute(select(Incident).order_by(desc(Incident.id)).limit(12))).scalars()
    ]

    return {
        "mode": "paper",
        "now_iso": iso(now),
        "state": state,
        "state_message": state_msg,
        "money": {
            "starting_cash": start,
            "equity": equity,
            "cash": cash,
            "invested": invested,
            "invested_pct": invested / equity * 100 if equity > 0 else 0.0,
            "total_pnl": equity - start,
            "total_pnl_pct": (equity / start - 1) * 100 if start else 0.0,
            "today_pnl": equity - day_start_eq,
            "today_pnl_pct": (equity / day_start_eq - 1) * 100 if day_start_eq else 0.0,
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "fees_paid": float(fees),
            "peak_equity": peak,
            "drawdown_pct": (1 - equity / peak) * 100 if peak > 0 else 0.0,
        },
        "trading": {
            "trades_total": int(n_fills),
            "trades_today": int(today_fills),
            "closed_trades": len(sells),
            "win_rate_pct": len(wins) / len(sells) * 100 if sells else None,
            "best_trade": max(sells) if sells else None,
            "worst_trade": min(sells) if sells else None,
        },
        "prices": {
            sym: {"mid": marks[sym], "age_s": round(now - m.ts)} for sym, m in snaps.items()
        },
        "positions": pos_rows,
        "equity_curve": curve,
        "recent_trades": recent_trades,
        "recent_decisions": recent_decisions,
        "services": services,
        "strategy": {
            "champion": {
                "id": champ.id,
                "strategy": champ.strategy_name,
                "params": champ.params,
                "since_iso": iso(champ.promoted_at),
            }
            if champ
            else None,
            "candidates": candidates,
        },
        "ai": {
            "enabled": bool(orch_info.get("llm_enabled")),
            "circuit_open": bool(orch_info.get("llm_circuit_open")),
            "provider": orch_info.get("llm_provider") or "",
            "provider_label": orch_info.get("llm_label") or "",
            "model": orch_info.get("llm_model") or "",
            "daily_token_budget": orch_info.get("llm_daily_token_budget"),
            "tokens_today": int(llm_row[0]),
            "calls_today": int(llm_row[1]),
            "agents": agents,
        },
        "incidents": incidents,
        "bots": bots,
    }

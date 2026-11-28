"""A read-only status feed for the owner's JARVIS desktop app: GET /api/jarvis/v1/status.

JARVIS must never hold the dashboard password, because that password also unlocks every write route. This one path
skips the dashboard login (by exact match, in app.py) and checks its own token here instead, so the token reaches
nothing else: every other route still asks for the dashboard password, and this module only reads.

- Token: `Authorization: Bearer jvr_...` only (never a query string). Only its SHA-256 is kept, in SystemState
  `jarvis_read_token`, written solely by the server CLI (`trading-ai jarvis-token new|revoke|status`). No token made
  yet means every call is refused, whether or not the dashboard has a password.
- Refused: an `Origin` header (this is for a desktop app, not a web page), and any method but GET (405).
- Failed calls are counted per address apart from the dashboard's login guard (20 in 15 minutes, then 429) and raise
  no incident; the 30-a-minute limit counts only calls with a good token.
- The answer is built field by field: numbers, ids, symbols and fixed codes only. Nothing a model or a news item
  wrote, no incident or reason text, no keys, settings or server details.
- Real money: real-money shadow status only; anything past shadow needs a new review (security review of
  2026-11-28, `shadow-feed-review.md`). The `live` block is sent only when `jarvis_feed.live_status` is on in
  app.yaml (off by default); off, empty tables or any read error give `"live": null` and leave the rest unchanged.
  It is read field by field from the `live_view_*` projection only (never the executor package, never the
  /api/v2/live route, never a stored row or JSON column whole). Every string is a fixed enum, a real-money book id,
  a 3-letter currency or a pattern-checked symbol; a row that fails a check is dropped, not repaired. No positions,
  no reason or halt text, no order ids, quantities or limit prices. For the setup checklist an open book also
  carries two booleans: `sell_code_set` and `sell_locked` (never the code, its secret or the tries left). A book whose stage is not off or shadow is sent
  as `{id, market, stage, enabled, halted}` only, and none of its orders are sent. Nothing in `live` is added to
  the paper figures, and `mode` stays "paper".
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request, Response
from sqlalchemy import desc, func, select

from trading_ai.core.archive import not_archived
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    AgentStep,
    Book,
    BookSnapshot,
    CorporateAction,
    Decision,
    Heartbeat,
    Incident,
    LiveViewBook,
    LiveViewOrder,
    LiveViewStatus,
    MigrationReport,
)
from trading_ai.core.ops import KILL_SWITCH, TRADING_PAUSED, get_state
from trading_ai.core.timeutil import now_ts

PATH = "/api/jarvis/v1/status"
TOKEN_STATE = "jarvis_read_token"   # {"sha256", "created_at"}: written only by `trading-ai jarvis-token`
TOKEN_PREFIX = "jvr_"
MAX_TOKEN_LEN = 100
MAX_FAILURES, FAILURE_WINDOW_S = 20, 900
MAX_CALLS_PER_MINUTE = 30
MAX_POSITIONS = 25
RECENT_DECISIONS = 20
SERIES_DAYS = 90
SKIP_WINDOW_S = 7 * 86400
MAX_SKIPS_COUNTED = 5000

# Why a decision did not trade, as a fixed code (JARVIS turns each into plain words). Never the reason text itself:
# that is written by a model or holds prices, and the feed carries no free text.
REASON_CODES = ("not_enough_data", "price_moved", "rule_no_entry", "rule_skip_confirmed", "scout_pass",
                "strategist_pass", "desk_declined", "lead_unavailable", "forecast_unavailable", "news_unavailable",
                "budget_exhausted", "expired_unreviewed", "other")
NOT_TRADED = ("skipped", "deferred", "expired", "failed")


def reason_code(status: str, final: Any, degraded: Any, budget_hit: bool = False) -> str | None:
    """Classify a decision that did not trade from the code path that wrote it (desk/runner.py, desk/scheduler.py)."""
    if status not in NOT_TRADED:
        return None
    final = final if isinstance(final, dict) else {}
    reason = final.get("reason") if isinstance(final.get("reason"), str) else ""
    rationale = final.get("rationale") if isinstance(final.get("rationale"), str) else ""
    notes = [n for n in degraded if isinstance(n, str)] if isinstance(degraded, list) else []
    if status == "failed":
        return "other"
    if reason.startswith("not enough closed candles"):
        return "not_enough_data"
    if reason.startswith("price moved"):
        return "price_moved"
    if "(no Grok Bot run spent" in reason:
        return "rule_skip_confirmed"
    if reason.startswith("code plan:"):
        return "rule_no_entry"
    if reason.startswith("scout:"):
        return "scout_pass"
    if reason.startswith("strategist did not propose"):
        return "strategist_pass"
    if rationale.startswith("event expired before the desk could review it"):
        return "expired_unreviewed"
    if budget_hit:
        return "budget_exhausted"
    if any(n.startswith("desk lead unavailable") for n in notes) or rationale.startswith("Desk Lead unavailable"):
        return "lead_unavailable"
    if any(n.startswith("forecast unavailable") for n in notes):
        return "forecast_unavailable"
    if any(n.startswith("news unavailable") for n in notes):
        return "news_unavailable"
    if final.get("action") in ("skip", "defer", "hold"):
        return "desk_declined"
    return "other"


_CODE = re.compile(r"[A-Za-z0-9_:./\-]{1,40}")


def _code(x: Any) -> str | None:
    """A fixed code, id or symbol, or None: anything else (free text) never leaves the server."""
    return x if isinstance(x, str) and _CODE.fullmatch(x) else None


def _num(x: Any) -> float:
    return float(x) if isinstance(x, (int, float)) and math.isfinite(x) else 0.0


# ---------------------------------------------------------------- real money: shadow status only (see the docstring)
LIVE_BOOK_IDS = ("live:trading:crypto", "live:investing:crypto", "live:trading:us", "live:investing:us",
                 "live:investing:in")   # the same five as api/live_view.py (tested); a copy, so this module needs no route
LIVE_STAGES = ("off", "shadow", "approve", "autonomous")
SUPPORTED_STAGES = ("shadow", "approve", "autonomous")
OPEN_STAGES = ("off", "shadow")          # past these, a book is sent as {id, market, stage, enabled, halted} only
LIVE_MARKETS = ("crypto", "us", "in")
SHADOW_STATES = ("shadow_logged", "rejected_by_gate", "skipped_too_small", "stale", "not_mirrored")
MAX_SHADOW_ORDERS = 10
SHADOW_ORDERS_READ = 50                  # read a few more, so rows dropped by a check do not shorten the list
EXECUTOR_RUNNING_S = 180.0
# Readiness check name (as live/readiness.py stores it) -> fixed code. Unmapped checks are dropped.
CHECK_CODES = {"Paper trading history": "paper_days", "Completed paper trades": "round_trips",
               "Paper result after costs": "paper_net", "Profit factor": "profit_factor",
               "Largest fall from a peak": "max_drawdown", "Shadow history": "shadow_days",
               "Shadow orders": "shadow_orders"}
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9._/&-]{0,23}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")


def _finite(x: Any) -> float | None:
    """A finite number or None (never 0 in place of a bad value: a row with one is dropped)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return float(x)


def _stored_number(x: Any) -> float | None:
    """The first number in a stored readiness string ("60 days", "at least 1.2", "3.5%"), or None."""
    if not isinstance(x, str) or len(x) > 24:
        return None
    m = _NUMBER.search(x)
    return None if m is None else _finite(float(m.group()))


def _checks(readiness: Any) -> dict[str, Any] | None:
    if not isinstance(readiness, dict) or not isinstance(readiness.get("checks"), list):
        return None
    by_code: dict[str, dict[str, Any]] = {}
    for c in readiness["checks"]:
        if not isinstance(c, dict) or not isinstance(c.get("pass"), bool):
            continue
        code = CHECK_CODES.get(c["name"]) if isinstance(c.get("name"), str) else None
        if code is None or code in by_code:
            continue
        need = 0.0 if code == "paper_net" else _stored_number(c.get("need"))
        by_code[code] = {"name": code, "pass": c["pass"], "need": need, "have": _stored_number(c.get("have"))}
    checks = list(by_code.values())
    # The stored verdict, never recomputed; it can only be turned from true to false here (a dropped or failing check).
    ok = readiness.get("ready") is True and bool(checks) and all(c["pass"] for c in checks)
    return {"checks_pass": ok, "checks": checks}


async def live_status(sf: SessionFactory, now: float) -> dict[str, Any] | None:
    """The real-money shadow block, or None when the projection is empty."""
    async with sf() as s:
        st = await s.get(LiveViewStatus, 1)
        rows = list((await s.execute(select(LiveViewBook).order_by(LiveViewBook.id))).scalars())
        books: list[dict[str, Any]] = []
        shadow_books: list[str] = []
        for b in rows:
            if b.id not in LIVE_BOOK_IDS or b.market not in LIVE_MARKETS:
                continue
            stage = b.stage if b.stage in LIVE_STAGES else "unknown"
            out: dict[str, Any] = {"id": b.id, "market": b.market, "stage": stage, "enabled": b.enabled is True,
                                   "halted": b.halted_reason is not None}
            if stage in OPEN_STAGES:
                if not isinstance(b.currency, str) or not _CURRENCY.fullmatch(b.currency):
                    continue
                out["currency"] = b.currency
                out["readiness"] = _checks(b.readiness)
                sell = b.sell if isinstance(b.sell, dict) else {}
                out["sell_code_set"] = sell.get("code_set") is True   # for the setup checklist: booleans only
                out["sell_locked"] = sell.get("locked") is True
                if stage == "shadow":
                    shadow_books.append(b.id)
            books.append(out)
        orders: list[dict[str, Any]] = []
        week = 0
        if shadow_books:
            for o in (await s.execute(select(LiveViewOrder).where(
                    LiveViewOrder.book.in_(shadow_books), LiveViewOrder.state.in_(SHADOW_STATES))
                    .order_by(desc(LiveViewOrder.id)).limit(SHADOW_ORDERS_READ))).scalars():
                notional, created = _finite(o.notional), _finite(o.created_at)
                if (notional is None or created is None or o.side not in ("buy", "sell")
                        or not isinstance(o.symbol, str) or not _SYMBOL.fullmatch(o.symbol)):
                    continue
                if len(orders) < MAX_SHADOW_ORDERS:
                    orders.append({"book": o.book, "symbol": o.symbol, "side": o.side, "notional": round(notional, 2),
                                   "state": o.state, "created_at": created})
            week = int((await s.execute(select(func.count(LiveViewOrder.id)).where(
                LiveViewOrder.book.in_(shadow_books), LiveViewOrder.state == "shadow_logged",
                LiveViewOrder.created_at >= now - 7 * 86400))).scalar() or 0)
    if st is None and not books:
        return None
    seen = None if st is None else _finite(st.seen_at)
    return {
        "max_supported_stage": (st.max_supported_stage if st is not None and st.max_supported_stage in SUPPORTED_STAGES
                                else "unknown"),
        "executor": None if seen is None else {"running": now - seen < EXECUTOR_RUNNING_S,
                                               "seen_age_s": max(0, round(now - seen))},
        "books": books,
        "shadow_orders_7d": week,
        "shadow_orders": orders,
    }


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def check_token(sf: SessionFactory, presented: str) -> bool:
    if not presented.startswith(TOKEN_PREFIX) or len(presented) > MAX_TOKEN_LEN:
        return False
    async with sf() as s:
        st = await get_state(s, TOKEN_STATE)
    stored = (st or {}).get("sha256")
    return isinstance(stored, str) and bool(stored) and hmac.compare_digest(stored, token_hash(presented))


async def status(sf: SessionFactory, ctx: Any) -> dict[str, Any]:
    """The feed's answer. Same figures as the dashboard's overview, rebuilt as a fixed set of fields."""
    from trading_ai.api.v2 import _convert, _fx, book_view

    now = now_ts()
    rc = ctx.cfg.markets.reporting_currency
    async with sf() as s:
        books = list((await s.execute(select(Book).order_by(Book.id))).scalars())
        views = [await book_view(s, ctx, b, now) for b in books]
        fx = await _fx(s)
        beats = list((await s.execute(select(Heartbeat))).scalars())
        kill, paused = await get_state(s, KILL_SWITCH), await get_state(s, TRADING_PAUSED)
        incidents = (await s.execute(select(Incident.id).where(
            Incident.ts >= now - 86400, Incident.severity.in_(("error", "critical")), Incident.resolved.is_(False))
            .limit(10))).all()
        legacy = (await s.execute(select(MigrationReport.status).where(MigrationReport.kind == "legacy_account")
                                  .order_by(MigrationReport.id).limit(1))).scalar()
        gaps = (await s.execute(select(CorporateAction.id).where(
            CorporateAction.kind == "suspect", CorporateAction.applied_at.is_(None)).limit(1))).first()
        deferred = (await s.execute(select(Decision.id).where(Decision.status == "deferred", not_archived(Decision.book_id),
                                                              Decision.created_at >= now - 86400).limit(1))).first()
        recent = list((await s.execute(select(Decision).where(Decision.status != "queued", not_archived(Decision.book_id))
                                       .order_by(desc(Decision.id)).limit(RECENT_DECISIONS))).scalars())
        last = {}
        for b in books:
            last[b.id] = (await s.execute(select(Decision).where(Decision.book_id == b.id, Decision.status != "queued")
                                          .order_by(desc(Decision.id)).limit(1))).scalars().first()
        skipped = list((await s.execute(select(Decision.id, Decision.status, Decision.final, Decision.degraded).where(
            Decision.status.in_(NOT_TRADED), Decision.created_at >= now - SKIP_WINDOW_S, not_archived(Decision.book_id))
            .order_by(desc(Decision.id)).limit(MAX_SKIPS_COUNTED))).all())
        ids = {r.id for r in skipped} | {d.id for d in recent} | {d.id for d in last.values() if d is not None}
        budget_hit = set((await s.execute(select(AgentStep.decision_id).where(
            AgentStep.decision_id.in_(ids), AgentStep.fallback.like("budget_exhausted%")))).scalars()) if ids else set()
        # One point per day (the day's last snapshot), last 90 days, per book.
        day_last = (select(func.max(BookSnapshot.id)).where(BookSnapshot.ts >= now - SERIES_DAYS * 86400,
                                                         not_archived(BookSnapshot.book_id))
                    .group_by(BookSnapshot.book_id, func.floor(BookSnapshot.ts / 86400)))
        series: dict[str, list[list[float]]] = {}
        for sn in (await s.execute(select(BookSnapshot).where(BookSnapshot.id.in_(day_last))
                                   .order_by(BookSnapshot.ts))).scalars():
            series.setdefault(sn.book_id, []).append([sn.ts, round(sn.equity, 2), round(sn.net_contributed, 2)])
        # This calendar month (UTC): each book's first snapshot of the month is its starting point.
        month0 = datetime.fromtimestamp(now, UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        firsts = select(func.min(BookSnapshot.id)).where(BookSnapshot.ts >= month0, not_archived(BookSnapshot.book_id)).group_by(BookSnapshot.book_id)
        month_start = {sn.book_id: sn for sn in (await s.execute(select(BookSnapshot).where(
            BookSnapshot.id.in_(firsts)))).scalars()}
    budget = await ctx.budget_summary()
    live: dict[str, Any] | None = None
    if ctx.cfg.jarvis_feed.live_status:
        try:
            live = await live_status(sf, now)
        except Exception:   # tables missing, a bad row, anything: no real-money block, the paper feed is unaffected
            live = None

    def why(d: Decision | None) -> str | None:
        return None if d is None else reason_code(d.status, d.final, d.degraded, d.id in budget_hit)

    skips_7d: dict[str, int] = {}
    for r in skipped:
        code = reason_code(r.status, r.final, r.degraded, r.id in budget_hit) or "other"
        skips_7d[code] = skips_7d.get(code, 0) + 1

    month_pnl = 0.0
    month_partial = False
    for v in views:
        start = month_start.get(v["id"])
        made = None if start is None else (v["equity"] - start.equity) - (v["net_contributed"] - start.net_contributed)
        usd = None if made is None else _convert(made, v["currency"], "USD", fx)
        if usd is None:
            month_partial = True
            continue
        month_pnl += usd

    def book_out(v: dict[str, Any]) -> dict[str, Any]:
        d = last.get(v["id"])
        held = sorted(v["positions"], key=lambda p: abs(_num(p["value"])), reverse=True)[:MAX_POSITIONS]
        return {"id": v["id"], "mode": v["mode"], "market": v["market"], "currency": v["currency"],
                "status": v["status"], "halted": bool(v["halted"]),
                "equity": _num(v["equity"]), "pnl": _num(v["pnl"]), "cash": _num(v["cash"]),
                "net_contributed": _num(v["net_contributed"]), "realized": _num(v["realized"]),
                "unrealized": _num(v["unrealized"]), "fees_paid": _num(v["fees_paid"]),
                "daily_pnl": _num(v["daily_pnl"]), "positions_value": _num(v["positions_value"]),
                "stale_marks": int(v["stale_marks"]), "positions_total": len(v["positions"]),
                "positions": [{"symbol": p["symbol"], "side": "short" if p["side"] == "short" else "long",
                               "qty": _num(p["qty"]), "value": _num(p["value"]), "unrealized": _num(p["unrealized"]),
                               "weight": _num(p["weight"])} for p in held],
                "last_decision": None if d is None else {
                    "id": d.id, "action": _code(d.action), "status": d.status, "reason_code": why(d),
                    "decided_at": d.decided_at},
                "series": series.get(v["id"], [])}

    total_eq = total_contrib = total_cash = total_day = 0.0
    partial = False
    by_market: dict[str, dict[str, Any]] = {}
    for v in views:
        eq, nc = _convert(v["equity"], v["currency"], rc, fx), _convert(v["net_contributed"], v["currency"], rc, fx)
        if eq is None or nc is None:
            partial = True       # no FX rate yet: left out of the totals, as on the dashboard
            continue
        total_eq += eq
        total_contrib += nc
        total_cash += _convert(_num(v["cash"]), v["currency"], rc, fx) or 0.0
        total_day += _convert(_num(v["daily_pnl"]), v["currency"], rc, fx) or 0.0
        m = by_market.setdefault(v["market"], {"equity": 0.0, "pnl": 0.0, "currency": v["currency"], "equity_local": 0.0})
        m["equity"] += eq
        m["pnl"] += eq - nc
        m["equity_local"] += v["equity"]

    attention: list[dict[str, str]] = []

    def need(level: str, kind: str) -> None:
        attention.append({"level": level, "kind": kind})

    for v in views:
        if v["halted"]:
            need("critical", "book_halted")
        if v["stale_marks"]:
            need("warning", "stale_prices")
    if legacy == "pending_assignment":
        need("action", "legacy_unassigned")
    if gaps:
        need("warning", "price_gap")
    if budget.get("exhausted"):
        need("warning", "ai_budget_exhausted")
    if (kill or {}).get("active"):
        need("critical", "kill_switch")
    if (paused or {}).get("active"):
        need("critical", "trading_paused")
    if deferred:
        need("info", "decision_deferred")
    for hb in beats:
        if hb.service != "api" and now - hb.ts > ctx.cfg.supervisor.heartbeat_timeout_seconds:
            need("warning", "service_silent")
    if incidents:
        need("error", "incident")

    return {
        "mode": "paper",
        "now": now,
        "reporting_currency": rc,
        "combined": {"equity": total_eq, "pnl": total_eq - total_contrib, "cash": total_cash, "daily_pnl": total_day,
                     "net_contributed": total_contrib, "partial": partial, "by_market": by_market},
        "books": [book_out(v) for v in views if not v["id"].startswith("lab:")],
        "flags": {"kill_switch": {"active": bool((kill or {}).get("active"))},
                  "trading_paused": {"active": bool((paused or {}).get("active"))}},
        "services": {hb.service: {"status": hb.status, "age_s": round(now - hb.ts, 1)} for hb in beats},
        "attention": attention[:10],
        "recent_decisions": [{"id": d.id, "book_id": d.book_id, "symbol": _code(d.symbol), "kind": _code(d.kind), "action": _code(d.action),
                              "status": d.status, "reason_code": why(d), "decided_at": d.decided_at} for d in recent],
        "skips_7d": skips_7d,
        "goal": {"month_pnl_usd": round(month_pnl, 2), "partial": month_partial, "month_start": month0},
        "live": live,   # real-money shadow status, kept apart: never added to the paper figures above
    }


def build_jarvis_router(sf: SessionFactory, ctx: Any) -> APIRouter:
    r = APIRouter()
    calls: deque[float] = deque()
    failures: dict[str, deque[float]] = {}

    @r.api_route(PATH, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    async def jarvis_status(request: Request) -> Response:
        from trading_ai.api.security import client_ip

        if request.method != "GET":
            return Response("read only", status_code=405, headers={"Allow": "GET"})
        if request.headers.get("origin"):
            return Response("not for web pages", status_code=403)
        ip = client_ip(request)
        clock = time.monotonic()
        failed = failures.setdefault(ip, deque())
        while failed and clock - failed[0] > FAILURE_WINDOW_S:
            failed.popleft()
        if len(failed) >= MAX_FAILURES:
            return Response("too many failed attempts", status_code=429, headers={"Retry-After": str(FAILURE_WINDOW_S)})
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not await check_token(sf, token):
            failed.append(clock)
            return Response("unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})
        while calls and clock - calls[0] > 60:
            calls.popleft()
        if len(calls) >= MAX_CALLS_PER_MINUTE:
            return Response("rate limited", status_code=429, headers={"Retry-After": "30"})
        calls.append(clock)
        return Response(json.dumps(await status(sf, ctx)), media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    return r

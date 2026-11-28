"""Dashboard API. v1 GET endpoints are read-only; v2 (api/v2.py) adds request-only mutations.

No endpoint can change a balance or create a buy order: mutations append requests that the ledger
service validates and applies."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import desc, select

from trading_ai.api.security import LoginGuard, PasswordChecker, client_ip
from trading_ai.api.summary import build_summary
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    Account,
    AgentRun,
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
from trading_ai.core.ops import report_incident
from trading_ai.core.timeutil import iso, now_ts
from trading_ai.pipeline import panel


def _row(obj: Any, cols: list[str]) -> dict[str, Any]:
    d = {c: getattr(obj, c) for c in cols}
    for k in ("ts", "created_at", "promoted_at", "updated_at"):
        if k in d and isinstance(d[k], float):
            d[k + "_iso"] = iso(d[k])
    return d


def _tested(bt: Any) -> dict[str, Any] | None:
    """Plain summary of a strategy's walk-forward test against the strategy it would replace."""
    if not isinstance(bt, dict) or not isinstance(bt.get("candidate"), dict):
        return None
    c, h = bt["candidate"], bt.get("champion") or {}
    return {
        "return": c.get("total_return"),
        "current_return": h.get("total_return"),
        "max_drawdown": c.get("max_drawdown"),
        "current_max_drawdown": h.get("max_drawdown"),
        "trades": c.get("n_trades"),
        "reasons": [str(x) for x in bt.get("reasons") or []][:4],
    }


STATIC_DIR = Path(__file__).with_name("static")
INDEX_FILE = STATIC_DIR / "index.html"
JS_FILE = STATIC_DIR / "dashboard.js"
STATIC_TYPES = {".js": "application/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
MAX_BODY_BYTES = 64 * 1024
PUBLIC_FLAGS = {"kill_switch", "trading_paused", "legacy_migrated", "desk_provider"}  # never secrets

# Applied to every response, including login prompts and errors.
# The dashboard has no inline script or event handlers; styles stay inline (style attributes),
# which is why style-src allows 'unsafe-inline'. Scripts may only come from this origin.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    # Account and trading data must not be cached by browsers or proxies.
    "Cache-Control": "no-store",
}


log = logging.getLogger(__name__)
AlertHook = Callable[[str, str, str], Awaitable[None]]  # (kind, severity, message)


def create_app(
    sf: SessionFactory,
    password: str | None = None,
    user: str = "admin",
    starting_cash: float = 10_000.0,
    on_alert: AlertHook | None = None,
    password_hash: str | None = None,
    pipeline_db_path: str | None = None,
    v2: Any = None,
) -> FastAPI:
    """Read-only dashboard. If `password` is set, every page except /healthz needs HTTP Basic auth.

    Repeated wrong passwords are rate-limited per address, recorded as incidents and passed to
    `on_alert` (for example an outbound webhook)."""
    app = FastAPI(title="Trading AI (paper)", docs_url=None, redoc_url=None, openapi_url=None)

    if password or password_hash:
        expected_user = user.encode()
        checker = PasswordChecker(password, password_hash)
        guard = LoginGuard()

        async def _notify(kind: str, severity: str, message: str) -> None:
            await report_incident(sf, "api", severity, kind, message)
            if on_alert is not None:
                await on_alert(kind, severity, message)

        @app.middleware("http")
        async def require_login(request: Request, call_next: Any) -> Response:
            # /mcp authenticates with its own connector token (api/mcp.py), never the dashboard password, and so
            # does the JARVIS status feed (api/jarvis_feed.py, read only). Exact paths only.
            if request.url.path in ("/healthz", "/mcp", "/api/jarvis/v1/status"):
                return await call_next(request)
            ip = client_ip(request)
            wait = guard.retry_after(ip)
            if wait > 0:
                return Response(
                    "Too many failed logins. Try again later.",
                    status_code=429,
                    headers={"Retry-After": str(int(wait) + 1)},
                )
            header = request.headers.get("authorization", "")
            if header.lower().startswith("basic "):
                try:
                    u, _, pw = base64.b64decode(header[6:]).partition(b":")
                except (ValueError, binascii.Error):
                    u, pw = b"", b""
                # Both checks always run, so the response does not reveal which part was wrong.
                user_ok = hmac.compare_digest(u, expected_user)
                pw_ok = checker.check(pw)
                if user_ok and pw_ok:
                    guard.record_success(ip)
                    return await call_next(request)
                # Wrong credentials were supplied: count it. Never log the username or password.
                await asyncio.sleep(0.5)  # slow down password guessing
                result = guard.record_failure(ip)
                log.warning(
                    "dashboard login failed from %s (%d failures from this address recently)",
                    ip,
                    result.ip_failures,
                )
                if result.newly_blocked:
                    await _notify(
                        "login_blocked",
                        "warning",
                        f"Dashboard: {result.ip_failures} failed logins from {ip}. "
                        "That address is blocked for 15 minutes.",
                    )
                if result.global_threshold_crossed:
                    await _notify(
                        "login_flood",
                        "critical",
                        f"Dashboard: {guard.max_global} failed logins in 15 minutes from any "
                        "address. Possible password guessing; check the logs.",
                    )
            else:
                await asyncio.sleep(0.5)  # plain visit: slow down scanners, not counted
            return Response(
                "Login required",
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Trading AI", charset="UTF-8"'},
            )

    @app.middleware("http")
    async def limit_body(request: Request, call_next: Any) -> Response:
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            try:
                size = int(request.headers.get("content-length") or 0)
            except ValueError:
                size = MAX_BODY_BYTES + 1
            if size > MAX_BODY_BYTES or "content-length" not in request.headers:
                return Response("request body missing a length or too large", status_code=413)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        now = now_ts()
        async with sf() as s:
            hbs = list((await s.execute(select(Heartbeat))).scalars())
            states = list((await s.execute(select(SystemState))).scalars())
        return {
            "mode": "paper",
            "now": iso(now),
            "services": [
                {
                    "service": h.service,
                    "status": h.status,
                    "age_s": round(now - h.ts, 1),
                    "info": h.info,
                }
                for h in hbs
            ],
            "flags": {st.key: st.value for st in states if st.key in PUBLIC_FLAGS},
        }

    @app.get("/api/portfolio")
    async def portfolio() -> dict[str, Any]:
        async with sf() as s:
            acct = await s.get(Account, 1)
            pos = list((await s.execute(select(Position))).scalars())
            snaps = {m.symbol: m for m in (await s.execute(select(MarketSnapshot))).scalars()}
            hist = list(
                (
                    await s.execute(
                        select(PortfolioSnapshot).order_by(desc(PortfolioSnapshot.ts)).limit(1440)
                    )
                ).scalars()
            )
        positions = []
        mv = 0.0
        for p in pos:
            m = snaps.get(p.symbol)
            mark = (m.bid + m.ask) / 2 if m else p.avg_price
            val = p.qty * mark
            mv += val
            positions.append(
                {
                    "symbol": p.symbol,
                    "qty": p.qty,
                    "avg_price": p.avg_price,
                    "mark": mark,
                    "value": val,
                    "unrealized_pnl": p.qty * (mark - p.avg_price),
                    "realized_pnl": p.realized_pnl,
                }
            )
        equity = (acct.cash + mv) if acct else None
        return {
            "cash": acct.cash if acct else None,
            "equity": equity,
            "starting_cash": acct.starting_cash if acct else None,
            "return_pct": (equity / acct.starting_cash - 1) * 100 if acct and equity else None,
            "peak_equity": acct.peak_equity if acct else None,
            "positions": positions,
            "equity_curve": [[h.ts, h.equity] for h in reversed(hist)],
            "disclaimer": "Paper trading only. Past simulated results do not predict future returns.",
        }

    @app.get("/api/fills")
    async def fills(limit: int = Query(100, ge=1, le=1000)) -> list[dict[str, Any]]:
        async with sf() as s:
            rows = (
                await s.execute(select(FillRow).order_by(desc(FillRow.id)).limit(limit))
            ).scalars()
            return [
                _row(
                    r,
                    [
                        "id",
                        "ts",
                        "symbol",
                        "side",
                        "qty",
                        "price",
                        "notional",
                        "fee",
                        "slippage_bps",
                        "realized_pnl",
                        "strategy_version_id",
                    ],
                )
                for r in rows
            ]

    @app.get("/api/decisions")
    async def decisions(limit: int = Query(100, ge=1, le=1000)) -> list[dict[str, Any]]:
        async with sf() as s:
            rows = (
                await s.execute(
                    select(RiskDecisionRow).order_by(desc(RiskDecisionRow.id)).limit(limit)
                )
            ).scalars()
            return [
                _row(
                    r,
                    [
                        "id",
                        "ts",
                        "intent_id",
                        "symbol",
                        "outcome",
                        "requested_weight",
                        "approved_weight",
                        "side",
                        "notional",
                        "reasons",
                    ],
                )
                for r in rows
            ]

    @app.get("/api/strategies")
    async def strategies() -> list[dict[str, Any]]:
        async with sf() as s:
            rows = (
                await s.execute(select(StrategyVersion).order_by(desc(StrategyVersion.id)))
            ).scalars()
            return [
                _row(
                    r,
                    [
                        "id",
                        "strategy_name",
                        "params",
                        "status",
                        "parent_id",
                        "replaced_version_id",
                        "created_at",
                        "created_by",
                        "promoted_at",
                        "notes",
                    ],
                )
                | {"tested": _tested(r.backtest)}
                for r in rows
            ]

    @app.get("/api/agents")
    async def agents(
        limit: int = Query(50, ge=1, le=500), agent: str | None = Query(None, max_length=32)
    ) -> list[dict[str, Any]]:
        async with sf() as s:
            q = select(AgentRun).order_by(desc(AgentRun.id)).limit(limit)
            if agent:
                q = q.where(AgentRun.agent == agent)
            rows = (await s.execute(q)).scalars()
            return [
                _row(
                    r,
                    [
                        "id",
                        "ts",
                        "agent",
                        "used_llm",
                        "model",
                        "prompt_tokens",
                        "completion_tokens",
                        "ok",
                        "output",
                        "error",
                    ],
                )
                for r in rows
            ]

    @app.get("/api/incidents")
    async def incidents(limit: int = Query(100, ge=1, le=1000)) -> list[dict[str, Any]]:
        async with sf() as s:
            rows = (
                await s.execute(select(Incident).order_by(desc(Incident.id)).limit(limit))
            ).scalars()
            return [
                _row(r, ["id", "ts", "service", "severity", "kind", "message", "analysis"])
                for r in rows
            ]

    @app.get("/api/summary")
    async def summary() -> dict[str, Any]:
        async with sf() as s:
            return await build_summary(s, starting_cash)

    @app.get("/api/pipeline")
    async def pipeline_status() -> dict[str, Any]:
        """Read-only Stage 3 status. Shadow mode only; the panel never shows a way to open a trade."""
        if not pipeline_db_path:
            return {"configured": False, "mode": "shadow", "trade_opening": "disabled"}
        try:
            return {"configured": True, **panel.snapshot(pipeline_db_path)}
        except sqlite3.Error:
            return {"configured": True, "available": False, "error": "pipeline database unreadable"}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return HTMLResponse(INDEX_FILE.read_text(encoding="utf-8"))

    @app.get("/static/{name}")
    async def static_file(name: str) -> Response:
        # Flat allowlist: only files that exist directly in static/ with a known type. No paths.
        path = STATIC_DIR / name
        if "/" in name or "\\" in name or name.startswith(".") or path.suffix not in STATIC_TYPES                 or not path.is_file():
            return Response("not found", status_code=404)
        return Response(path.read_bytes(), media_type=STATIC_TYPES[path.suffix])

    if v2 is not None:
        from fastapi import HTTPException

        from trading_ai.api.jarvis_feed import build_jarvis_router
        from trading_ai.api.v2 import build_router, guard_mutation

        app.include_router(build_jarvis_router(sf, v2))

        @app.middleware("http")
        async def v2_mutation_guard(request: Request, call_next: Any) -> Response:
            # Runs before body parsing: CSRF header, same-origin and JSON-only for every v2 mutation.
            if request.url.path.startswith("/api/v2/") and request.method not in ("GET", "HEAD", "OPTIONS"):
                try:
                    guard_mutation(request)
                except HTTPException as e:
                    return Response(f'{{"detail": "{e.detail}"}}', status_code=e.status_code,
                                    media_type="application/json")
            return await call_next(request)

        app.include_router(build_router(sf, v2))
        from trading_ai.api.live_view import build_live_router

        app.include_router(build_live_router(sf, v2))
        from trading_ai.api.goal_view import build_goal_router
        from trading_ai.api.why_view import build_why_router

        app.include_router(build_goal_router(sf, v2))
        app.include_router(build_why_router(sf))
        from trading_ai.api.mcp import build_mcp_router

        app.include_router(build_mcp_router(sf))

    return app

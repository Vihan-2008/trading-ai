"""Dashboard routes for real money (docs/LIVE_TRADING_DESIGN.md, sections 5.6 and 7): read-only, plus Halt and Sell.

The dashboard reads the projection the executor publishes (live_view_*). It may write two requests: a halt, which
can only stop real-money trading, and a sell request for one live book carrying the owner's one-time sell code. This
module only stores the code; the executor alone can check it, against a secret this app never sees, and blanks it once
processed. The code is never logged or returned. The dashboard never enables, arms, approves, resumes or changes a
cap; those are commands typed on the server. This module does not import the executor package.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    LiveHaltRequest,
    LiveSellRequest,
    LiveViewBook,
    LiveViewOrder,
    LiveViewStatus,
)
from trading_ai.core.ops import get_state
from trading_ai.core.timeutil import now_ts

EXECUTOR_RUNNING_S = 180.0
LIVE_BOOK_IDS = ("live:trading:crypto", "live:investing:crypto", "live:trading:us", "live:investing:us",
                 "live:investing:in")


class HaltBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["all", "live:trading:crypto", "live:investing:crypto", "live:trading:us", "live:investing:us",
                   "live:investing:in"] = Field(...)


class SellBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(..., min_length=36, max_length=36)
    book: Literal["live:trading:crypto", "live:investing:crypto", "live:trading:us", "live:investing:us",
                  "live:investing:in"]
    action: Literal["sell_all", "remove"]
    code: str = Field(..., pattern=r"^[0-9]{6}$")


def build_live_router(sf: SessionFactory, ctx: Any = None) -> APIRouter:
    from trading_ai.api.v2 import guard_mutation

    r = APIRouter(prefix="/api/v2/live")

    @r.get("")
    async def live() -> dict[str, Any]:
        from trading_ai.api.jarvis_feed import TOKEN_STATE

        now = now_ts()
        async with sf() as s:
            token = await get_state(s, TOKEN_STATE)
            st = await s.get(LiveViewStatus, 1)
            books = list((await s.execute(select(LiveViewBook).order_by(LiveViewBook.id))).scalars())
            orders = list((await s.execute(select(LiveViewOrder).order_by(desc(LiveViewOrder.id)).limit(50))).scalars())
            reqs = list((await s.execute(select(LiveHaltRequest).order_by(desc(LiveHaltRequest.id)).limit(20))).scalars())
            sells = list((await s.execute(select(LiveSellRequest).order_by(desc(LiveSellRequest.id)).limit(20))).scalars())
        sha = token.get("sha256") if token else None
        return {
            "max_supported_stage": st.max_supported_stage if st else "shadow",
            "executor": None if st is None else {
                "seen_at": st.seen_at, "running": now - st.seen_at < EXECUTOR_RUNNING_S,
                "image_commit": st.image_commit, "limits_hash": st.limits_hash},
            "books": [{
                "id": b.id, "market": b.market, "source_book": b.source_book, "currency": b.currency,
                "stage": b.stage, "enabled": b.enabled, "halted_reason": b.halted_reason, "caps": b.caps,
                "usage": b.usage, "positions": b.positions, "readiness": b.readiness, "updated_at": b.updated_at,
                "sell": _sell_view(b.sell),
            } for b in books],
            "orders": [{
                "id": o.id, "book": o.book, "symbol": o.symbol, "side": o.side, "qty": o.qty, "notional": o.notional,
                "limit_price": o.limit_price, "state": o.state, "reason": o.reason, "created_at": o.created_at,
            } for o in orders],
            "halt_requests": [{"id": q.id, "scope": q.scope, "requested_at": q.requested_at, "status": q.status,
                               "applied_at": q.applied_at} for q in reqs],
            # Never the code: only what happened to each request.
            "sell_requests": [{"request_key": q.request_key, "book": q.book, "action": q.action,
                               "requested_at": q.requested_at, "status": q.status, "reason": q.reason,
                               "applied_at": q.applied_at} for q in sells],
            # Setup checklist: whether a JARVIS read token exists, never the token or its hash.
            # and whether the feed shares real-money status with JARVIS (jarvis_feed.live_status in config/app.yaml).
            "setup": {"jarvis_token_set": isinstance(sha, str) and bool(sha),
                      "jarvis_live_status": bool(ctx is not None and ctx.cfg.jarvis_feed.live_status)},
        }

    @r.post("/sell")
    async def sell(body: SellBody, request: Request) -> dict[str, Any]:
        guard_mutation(request)
        try:
            key = str(uuid.UUID(body.request_key))
        except ValueError:
            raise HTTPException(422, {"errors": ["bad request key"]}) from None
        async with sf() as s:
            old = (await s.execute(select(LiveSellRequest).where(LiveSellRequest.request_key == key))).scalars().first()
            if old is not None:  # a resend: the same request, never a second sale
                return {"request_key": key, "status": old.status}
            st = await s.get(LiveViewStatus, 1)
            if st is None or now_ts() - st.seen_at >= EXECUTOR_RUNNING_S:
                # Nothing could check the code, so it is never stored: no code waits in this database.
                raise HTTPException(409, {"errors": ["the real-money executor is not running"]})
            s.add(LiveSellRequest(request_key=key, book=body.book, action=body.action, code=body.code,
                                  requested_by="user", requested_at=now_ts(), status="pending"))
            await s.commit()
        return {"request_key": key, "status": "pending"}

    @r.post("/halt")
    async def halt(body: HaltBody, request: Request) -> dict[str, Any]:
        guard_mutation(request)
        if body.scope != "all" and body.scope not in LIVE_BOOK_IDS:
            raise HTTPException(422, "unknown real-money book")
        async with sf() as s:
            pending = (await s.execute(select(LiveHaltRequest).where(
                LiveHaltRequest.scope == body.scope, LiveHaltRequest.status == "pending"))).scalars().first()
            if pending is not None:  # one waiting request per scope is enough
                return {"id": pending.id, "status": "pending"}
            row = LiveHaltRequest(scope=body.scope, requested_by="user", requested_at=now_ts(), status="pending")
            s.add(row)
            await s.commit()
            return {"id": row.id, "status": "pending"}

    return r


SELL_VIEW_KEYS = ("code_set", "locked", "tries_left", "sale")


def _sell_view(v: Any) -> dict[str, Any] | None:
    """Only the published fields, so a forged projection row cannot smuggle anything else to the page."""
    if not isinstance(v, dict):
        return None
    return {k: v.get(k) for k in SELL_VIEW_KEYS}

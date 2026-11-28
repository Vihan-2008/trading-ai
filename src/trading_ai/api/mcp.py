"""Minimal MCP server (Streamable HTTP transport, JSON responses) for the Grok Bot desk connector.

Endpoint: POST /mcp with JSON-RPC 2.0. Methods: initialize, notifications/*, ping, tools/list, tools/call.
Auth: `Authorization: Bearer <token>` (a dedicated connector token; only its SHA-256 is stored). Not the
dashboard password, so the Bot never holds dashboard access. The dashboard's Basic auth does not apply here.
Tools: list_pending_reviews, get_review_pack, submit_review. None can create orders, change balances, read
secrets or reach other parts of the API. Origin is checked (DNS-rebinding protection) and calls are rate limited.
"""

from __future__ import annotations

import json
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, Request, Response

from trading_ai.core.db import SessionFactory
from trading_ai.desk import grokbot

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_CALLS_PER_MINUTE = 120

TOOLS = [
    {
        "name": "list_pending_reviews",
        "title": "List decisions waiting for a review",
        "description": "Paper-trading decisions that are waiting for your desk review, with their deadlines.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_review_pack",
        "title": "Get the evidence pack for one decision",
        "description": "Everything needed to review one paper-trading decision: the code-computed plan, indicators, "
                       "forecast status, book state, the six role instructions, rules, and the output schema.",
        "inputSchema": {"type": "object", "properties": {"decision_id": {"type": "integer"}},
                        "required": ["decision_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "submit_review",
        "title": "Submit the desk review for one decision",
        "description": "Submit one JSON object with scout (optional), news, chart, strategist, skeptic and lead, "
                       "matching output_schema from get_review_pack. Advisory only: code enforces all limits.",
        "inputSchema": {"type": "object", "properties": {"decision_id": {"type": "integer"},
                                                         "review": {"type": "object"}},
                        "required": ["decision_id", "review"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    },
]


def _rpc(id_: Any, result: Any = None, error: tuple[int, str] | None = None) -> dict[str, Any]:
    if error:
        return {"jsonrpc": "2.0", "id": id_, "error": {"code": error[0], "message": error[1]}}
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _tool_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if isinstance(payload, dict):
        out["structuredContent"] = payload
    else:
        out["structuredContent"] = {"items": payload}
    return out


def build_mcp_router(sf: SessionFactory) -> APIRouter:
    r = APIRouter()
    calls: deque[float] = deque()
    failures: dict[str, deque[float]] = {}

    async def _auth(request: Request) -> Response | None:
        from trading_ai.api.security import client_ip

        ip = client_ip(request)
        now0 = time.monotonic()
        fq = failures.setdefault(ip, deque())
        while fq and now0 - fq[0] > 900:
            fq.popleft()
        if len(fq) >= 20:
            return Response("too many failed attempts", status_code=429, headers={"Retry-After": "900"})
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1].rstrip("/") != request.headers.get("host", ""):
            return Response("cross-origin request refused", status_code=403)
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not await grokbot.check_mcp_token(sf, token):
            fq.append(now0)
            return Response("unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})
        now = time.monotonic()
        while calls and now - calls[0] > 60:
            calls.popleft()
        if len(calls) >= MAX_CALLS_PER_MINUTE:
            return Response("rate limited", status_code=429, headers={"Retry-After": "30"})
        calls.append(now)
        return None

    async def _handle(msg: dict[str, Any]) -> dict[str, Any] | None:
        method, id_ = msg.get("method"), msg.get("id")
        params = msg.get("params") or {}
        if not isinstance(method, str):
            return _rpc(id_, error=(-32600, "invalid request"))
        if method.startswith("notifications/"):
            return None
        if method == "initialize":
            v = params.get("protocolVersion")
            return _rpc(id_, {"protocolVersion": v if v in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                              "capabilities": {"tools": {"listChanged": False}},
                              "serverInfo": {"name": "paper-trading-desk", "version": "2.0"},
                              "instructions": "Paper trading only. Review decisions with get_review_pack and "
                                              "submit_review. You cannot place orders or change balances."})
        if method == "ping":
            return _rpc(id_, {})
        if method == "tools/list":
            return _rpc(id_, {"tools": TOOLS})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            try:
                if name == "list_pending_reviews":
                    return _rpc(id_, _tool_result(await grokbot.pending_reviews(sf)))
                if name == "get_review_pack":
                    pack = await grokbot.review_pack(sf, int(args["decision_id"]))
                    return _rpc(id_, _tool_result(pack, is_error="error" in pack))
                if name == "submit_review":
                    review = args.get("review")
                    if isinstance(review, str):  # some clients send the object as a JSON string
                        review = json.loads(review)
                    if not isinstance(review, dict):
                        return _rpc(id_, _tool_result({"ok": False, "error": "review must be a JSON object"}, True))
                    res = await grokbot.submit_review(sf, int(args["decision_id"]), review)
                    return _rpc(id_, _tool_result(res, is_error=not res.get("ok")))
            except (KeyError, TypeError, ValueError) as e:
                return _rpc(id_, _tool_result({"ok": False, "error": f"bad arguments: {type(e).__name__}"}, True))
            return _rpc(id_, error=(-32602, f"unknown tool {name!r}"))
        return _rpc(id_, error=(-32601, f"method not found: {method}"))

    @r.post("/mcp")
    async def mcp(request: Request) -> Response:
        denied = await _auth(request)
        if denied is not None:
            return denied
        try:
            body = json.loads(await request.body())
        except ValueError:
            return Response(json.dumps(_rpc(None, error=(-32700, "parse error"))), media_type="application/json",
                            status_code=400)
        msgs = body if isinstance(body, list) else [body]
        out = [x for x in [await _handle(m) for m in msgs if isinstance(m, dict)] if x is not None]
        if not out:
            return Response(status_code=202)
        payload = out if isinstance(body, list) else out[0]
        return Response(json.dumps(payload, default=str), media_type="application/json")

    @r.get("/mcp")
    async def mcp_get() -> Response:
        return Response("this server does not offer an SSE stream", status_code=405, headers={"Allow": "POST"})

    return r

"""xAI Responses API client (official REST: POST https://api.x.ai/v1/responses).

Contract used (docs.x.ai, checked 2026-11-13):
  request : model, input=[{role, content}], reasoning={"effort": low|medium|high|xhigh},
            store=false, max_output_tokens, text.format (json_schema), tools=[{"type": "web_search",
            "filters": {"allowed_domains": [...]}}], include=["no_inline_citations"]
  response: output[] items; type "message" -> content[] type "output_text" -> text;
            web search calls appear as output items of a *search* type; `citations` lists every
            URL the server-side tool saw; usage.input_tokens / output_tokens /
            input_tokens_details.cached_tokens / output_tokens_details.reasoning_tokens
  errors  : 429 = rate limited (Retry-After honoured if present)

Parsing is defensive: a field that is missing is recorded as 0 / empty, never invented.
Every failure raises XAIError with a `kind` the desk maps to a documented fallback.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import SecretStr

from trading_ai.llm.grok import extract_json

EFFORTS = ("low", "medium", "high", "xhigh")


class XAIError(RuntimeError):
    def __init__(self, kind: str, message: str, retry_after: float | None = None) -> None:
        # kind: missing_credentials | timeout | rate_limited | auth | bad_request | server |
        #       malformed | network
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class XAIResult:
    text: str
    data: dict[str, Any] | None
    model: str
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    search_calls: int = 0
    citations: list[str] = field(default_factory=list)
    latency_ms: int = 0
    raw_usage: dict[str, Any] = field(default_factory=dict)


def _search_calls(resp: dict[str, Any]) -> int:
    n = sum(1 for item in resp.get("output", []) or [] if "search" in str(item.get("type", "")))
    usage = resp.get("usage") or {}
    for key in ("server_side_tool_usage", "server_side_tool_usage_details"):
        det = usage.get(key)
        if isinstance(det, dict):
            n = max(n, sum(int(v) for k, v in det.items() if "SEARCH" in str(k).upper() and str(v).isdigit()))
    if isinstance(usage.get("num_server_side_tools_used"), int):
        n = max(n, int(usage["num_server_side_tools_used"]))
    return n


def parse_response(resp: dict[str, Any], want_json: bool) -> XAIResult:
    texts: list[str] = []
    citations: list[str] = [str(c) for c in (resp.get("citations") or []) if isinstance(c, str)]
    for item in resp.get("output", []) or []:
        if item.get("type") != "message":
            continue
        for c in item.get("content", []) or []:
            if c.get("type") == "output_text":
                texts.append(str(c.get("text", "")))
                for a in c.get("annotations", []) or []:
                    url = a.get("url")
                    if isinstance(url, str) and url not in citations:
                        citations.append(url)
    text = "".join(texts).strip()
    if not text:
        raise XAIError("malformed", "response contained no output_text")
    data = None
    if want_json:
        try:
            data = extract_json(text)
        except (ValueError, json.JSONDecodeError) as e:
            raise XAIError("malformed", f"output is not a JSON object ({type(e).__name__})") from e
    usage = resp.get("usage") or {}
    in_det = usage.get("input_tokens_details") or {}
    out_det = usage.get("output_tokens_details") or {}
    return XAIResult(
        text=text, data=data, model=str(resp.get("model") or ""),
        input_tokens=int(usage.get("input_tokens") or 0),
        cached_tokens=int(in_det.get("cached_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        reasoning_tokens=int(out_det.get("reasoning_tokens") or 0),
        search_calls=_search_calls(resp), citations=citations, raw_usage=dict(usage),
    )


class XAIClient:
    provider = "xai"

    def __init__(
        self,
        api_key: SecretStr | None,
        base_url: str = "https://api.x.ai/v1",
        timeout_s: float = 60.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Any = asyncio.sleep,
    ) -> None:
        self._key = api_key
        self.max_retries = max_retries
        self._sleep = sleep
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_s, transport=transport)
        self._json_schema_ok = True  # downgraded once if the server rejects text.format

    @property
    def configured(self) -> bool:
        return bool(self._key and self._key.get_secret_value().strip())

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        assert self._key is not None
        return {"Authorization": f"Bearer {self._key.get_secret_value()}"}

    async def list_models(self) -> list[str]:
        if not self.configured:
            raise XAIError("missing_credentials", "XAI_API_KEY is not set")
        try:
            r = await self._client.get("models", headers=self._headers())
        except httpx.TimeoutException as e:
            raise XAIError("timeout", "listing models timed out") from e
        except httpx.HTTPError as e:
            raise XAIError("network", type(e).__name__) from e
        if r.status_code in (401, 403):
            raise XAIError("auth", f"HTTP {r.status_code}")
        if r.status_code >= 400:
            raise XAIError("server" if r.status_code >= 500 else "bad_request", f"HTTP {r.status_code}")
        return sorted(str(m.get("id")) for m in (r.json().get("data") or []))

    def build_body(self, model: str, effort: str, system: str, user: str, *, schema: dict[str, Any] | None,
                   schema_name: str, web_search: bool, allowed_domains: list[str] | None,
                   max_output_tokens: int) -> dict[str, Any]:
        if effort not in EFFORTS:
            raise ValueError(f"effort must be one of {EFFORTS}")
        body: dict[str, Any] = {
            "model": model,
            "input": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "reasoning": {"effort": effort},
            "store": False,
            "max_output_tokens": max_output_tokens,
        }
        if schema is not None and self._json_schema_ok:
            body["text"] = {"format": {"type": "json_schema", "name": schema_name, "schema": schema,
                                       "strict": True}}
        if web_search:
            tool: dict[str, Any] = {"type": "web_search"}
            if allowed_domains:
                tool["filters"] = {"allowed_domains": allowed_domains[:5]}
            body["tools"] = [tool]
            body["include"] = ["no_inline_citations"]
        return body

    async def respond(
        self,
        *,
        model: str,
        effort: str,
        system: str,
        user: str,
        schema: dict[str, Any] | None = None,
        schema_name: str = "output",
        web_search: bool = False,
        allowed_domains: list[str] | None = None,
        max_output_tokens: int = 2000,
    ) -> XAIResult:
        if not self.configured:
            raise XAIError("missing_credentials", "XAI_API_KEY is not set")
        last: XAIError | None = None
        for attempt in range(self.max_retries + 1):
            body = self.build_body(model, effort, system, user, schema=schema, schema_name=schema_name,
                                   web_search=web_search, allowed_domains=allowed_domains,
                                   max_output_tokens=max_output_tokens)
            t0 = time.monotonic()
            try:
                r = await self._client.post("responses", json=body, headers=self._headers())
            except httpx.TimeoutException:
                last = XAIError("timeout", f"no response within {self._client.timeout.read}s")
            except httpx.HTTPError as e:
                last = XAIError("network", type(e).__name__)
            else:
                if r.status_code == 200:
                    try:
                        out = parse_response(r.json(), want_json=schema is not None)
                    except ValueError as e:  # body not JSON
                        raise XAIError("malformed", "response body is not JSON") from e
                    out.latency_ms = int((time.monotonic() - t0) * 1000)
                    return out
                if r.status_code == 400 and "text" in body and self._json_schema_ok:
                    self._json_schema_ok = False  # retry once without structured output; we validate anyway
                    body2 = self.build_body(model, effort, system, user, schema=schema, schema_name=schema_name,
                                            web_search=web_search, allowed_domains=allowed_domains,
                                            max_output_tokens=max_output_tokens)
                    r = await self._client.post("responses", json=body2, headers=self._headers())
                    if r.status_code == 200:
                        try:
                            out = parse_response(r.json(), want_json=schema is not None)
                        except ValueError as e:
                            raise XAIError("malformed", "response body is not JSON") from e
                        out.latency_ms = int((time.monotonic() - t0) * 1000)
                        return out
                    raise XAIError("bad_request", f"HTTP {r.status_code}")
                if r.status_code in (401, 403):
                    raise XAIError("auth", f"HTTP {r.status_code}")
                if r.status_code == 429:
                    ra = r.headers.get("retry-after")
                    last = XAIError("rate_limited", "HTTP 429", float(ra) if ra and ra.replace(".", "").isdigit() else None)
                elif r.status_code >= 500:
                    last = XAIError("server", f"HTTP {r.status_code}")
                else:
                    raise XAIError("bad_request", f"HTTP {r.status_code}")
            if attempt < self.max_retries:
                wait = min(20.0, last.retry_after if last and last.retry_after else 1.5 * 2**attempt)
                await self._sleep(wait)
        raise last or XAIError("server", "no attempt was made")

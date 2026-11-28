"""Fake xAI Responses API + candle fixtures for desk tests (no network)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import numpy as np
from pydantic import SecretStr

from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import Candle
from trading_ai.llm.xai import XAIClient

NEWS_URL = "https://example-news.test/btc-etf-inflows"


def role_output(role: str, now_iso: str) -> dict[str, Any]:
    return {
        "scout": {"interpretation": "volume confirms", "worth_review": True, "evidence_refs": ["ind:rsi14"]},
        "news": {"items": [{"id": "x", "title": "Spot ETF inflows rise", "url": NEWS_URL, "source": "Example News",
                            "published_at": now_iso, "claim": "Inflows rose for a third day", "stance": "positive",
                            "material": True}], "conflicting": False, "summary": "mildly positive flows"},
        "chart": {"timeframe": "1h", "bias": "bullish", "evidence_refs": ["ind:ema20", "ind:ema50", "ind:bogus"],
                  "invalidation": "close below the stop", "invalidation_price": None, "forecast_considered": False,
                  "note": "uptrend pullback"},
        "strategist": {"action": "act", "size_multiplier": 1.0, "rationale": "pullback in uptrend",
                       "evidence_refs": ["ind:rsi14", "plan:size"]},
        "skeptic": {"objections": [{"claim": "volume is ordinary", "evidence_ref": "ind:volume_ratio",
                                    "severity": "low"}], "strongest_counter": "trend may roll over",
                    "invalidation": "close below EMA50", "material_conflict": False, "recommend": "proceed"},
        "lead": {"action": "act", "size_multiplier": 0.8, "rationale": "edge after costs; dissent is low severity",
                 "evidence_refs": ["ind:ema20", "plan:stop"], "dissent_resolution": "volume objection noted",
                 "expiry_minutes": 45, "conditions": {"max_entry_price": 10_000_000.0}, "confidence": 0.8},
    }[role]


class FakeXAI:
    """Counts calls; can be told to time out, 429, or return garbage for chosen roles."""

    def __init__(self, now_iso: str, fail: dict[str, str] | None = None) -> None:
        self.now_iso = now_iso
        self.fail = fail or {}
        self.calls: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = (((body.get("text") or {}).get("format") or {}).get("name") or "")
        role = name.removesuffix("_output")
        self.calls.append({"role": role, "effort": body["reasoning"]["effort"], "tools": body.get("tools"),
                           "model": body["model"], "store": body.get("store")})
        mode = self.fail.get(role) or self.fail.get("*")
        if mode == "timeout":
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if mode == "429":
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": "rate limited"})
        if mode == "garbage":
            text = "I think you should buy."
        else:
            text = json.dumps(role_output(role, self.now_iso))
        resp = {"model": body["model"], "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 1200, "output_tokens": 800,
                          "input_tokens_details": {"cached_tokens": 200},
                          "output_tokens_details": {"reasoning_tokens": 500}}}
        if body.get("tools"):
            resp["citations"] = [NEWS_URL]
            resp["output"].insert(0, {"type": "web_search_call", "status": "completed"})
        return httpx.Response(200, json=resp)

    def client(self) -> XAIClient:
        async def _nosleep(_s: float) -> None:
            return None

        return XAIClient(SecretStr("xai-test-key-not-real"), transport=httpx.MockTransport(self.handler),
                         max_retries=0, sleep=_nosleep)

    def roles(self) -> list[str]:
        return [c["role"] for c in self.calls]


async def seed_pullback(sf: SessionFactory, symbol: str, end_ts: float, interval_min: int = 60,
                        n_up: int = 150, n_dn: int = 6, seed: int = 1, base: float = 50_000.0,
                        down: bool = False) -> float:
    """Uptrend then a shallow pullback: chart() reports trend_pullback on the last candle. With `down`, the
    mirror image (downtrend then a shallow bounce: the short version of the setup).
    The last candle CLOSES at end_ts. Returns the last close."""
    rng = np.random.default_rng(seed)
    r = np.r_[np.full(n_up, 0.002), np.full(n_dn, -0.003)] + rng.normal(0, 0.0015, n_up + n_dn)
    if down:
        r = -r
    close = base * np.exp(np.cumsum(r))
    op = np.r_[base, close[:-1]]
    hi, lo = np.maximum(op, close) * 1.002, np.minimum(op, close) * 0.998
    n = len(close)
    step = interval_min * 60
    ts = end_ts - step - (n - 1 - np.arange(n)) * step
    async with sf() as s:
        await upsert(s, Candle, [{"symbol": symbol, "interval_min": interval_min, "ts": float(ts[i]),
                                  "open": float(op[i]), "high": float(hi[i]), "low": float(lo[i]),
                                  "close": float(close[i]), "volume": 10.0} for i in range(n)],
                     ["symbol", "interval_min", "ts"], ["open", "high", "low", "close", "volume"])
        await s.commit()
    return float(close[-1])


async def seed_flat(sf: SessionFactory, symbol: str, end_ts: float, interval_min: int, n: int = 400,
                    price: float = 100.0) -> None:
    step = interval_min * 60
    rng = np.random.default_rng(3)
    closes = price * np.exp(np.cumsum(rng.normal(0.0004, 0.004, n)))
    async with sf() as s:
        await upsert(s, Candle, [{"symbol": symbol, "interval_min": interval_min,
                                  "ts": end_ts - step - (n - 1 - i) * step, "open": float(closes[i]),
                                  "high": float(closes[i]) * 1.001, "low": float(closes[i]) * 0.999,
                                  "close": float(closes[i]), "volume": 5.0} for i in range(n)],
                     ["symbol", "interval_min", "ts"], ["open", "high", "low", "close", "volume"])
        await s.commit()

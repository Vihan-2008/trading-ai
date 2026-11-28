"""Groq token measurement. Hard caps: 30,000 total tokens and 40 requests, counting retries.

Modes:
  default            fixture prompts: a HARNESS CHECK only, not representative of production.
  --evidence FILE    production-sized prompts built by the production prompt builders (pipeline/ai_stages.py) from
                     real headlines and detected setups in FILE. This is the representative measurement.
Key: read from the environment variable GROQ_MEASURE_KEY only. Never read from a file, never printed, never written.
Model: openai/gpt-oss-20b only. Output: a JSON report with token counts. Completions are not saved.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
MODEL = "openai/gpt-oss-20b"
URL = "https://api.groq.com/openai/v1/chat/completions"
TOKEN_CAP = 30_000
REQUEST_CAP = 40
MAX_COMPLETION = 120
KEY_ENV = "GROQ_MEASURE_KEY"

# Fixture inputs (invented). Used only in the default harness-check mode.
HEADLINE_FIXTURES = [
    "Fixture A: exchange lists new token, trading volume rises",
    "Fixture B: regional weather report for the coastal valley",
    "Fixture C: network upgrade scheduled for next quarter, developers say",
    "Fixture D: local council approves new bus route",
]
SETUP_FIXTURE = (
    "Detected setups for FIXTURE/USD: volume_breakout (reference 100.0, ATR 1.5). "
    "Choose one name from the list or answer NONE. Reply with the name only."
)


@dataclass
class Meter:
    tokens: int = 0
    requests: int = 0
    retries: int = 0
    failures: int = 0
    stopped_by_cap: bool = False
    per_stage: dict[str, int] = field(default_factory=dict)
    per_stage_calls: dict[str, int] = field(default_factory=dict)

    def can_send(self, est_prompt_tokens: int) -> bool:
        return self.requests < REQUEST_CAP and self.tokens + est_prompt_tokens + MAX_COMPLETION <= TOKEN_CAP


def estimate_tokens(text: str) -> int:
    return len(text) // 3 + 20  # rough and deliberately high, so the cap check errs on the safe side


class CapReached(Exception):
    pass


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


async def _send(client: httpx.AsyncClient, key: str, stage: str, prompt: str, meter: Meter,
                sleep: Callable[[float], Awaitable[None]]) -> bool:
    est = estimate_tokens(prompt)
    if not meter.can_send(est):
        meter.stopped_by_cap = True
        raise CapReached(f"stopped before stage {stage}: next request would exceed a cap")
    body = {"model": MODEL, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MAX_COMPLETION, "temperature": 0}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for attempt in range(2):
        if attempt == 1:
            if not meter.can_send(est):
                meter.stopped_by_cap = True
                raise CapReached("stopped: retry would exceed a cap")
            meter.retries += 1
            await sleep(2.0)
        meter.requests += 1
        try:
            resp = await client.post(URL, json=body, headers=headers, timeout=30.0)
        except httpx.HTTPError:
            meter.failures += 1
            continue
        if resp.status_code in (429, 500, 502, 503, 504):
            continue
        if resp.status_code != 200:
            meter.failures += 1
            return False
        try:
            used = int(resp.json()["usage"]["total_tokens"])
        except (KeyError, TypeError, ValueError):
            meter.failures += 1
            return False
        meter.tokens += used
        meter.per_stage[stage] = meter.per_stage.get(stage, 0) + used
        meter.per_stage_calls[stage] = meter.per_stage_calls.get(stage, 0) + 1
        if meter.tokens >= TOKEN_CAP:  # stop immediately once the cap is reached, even after a good response
            meter.stopped_by_cap = True
            raise CapReached(f"token cap reached after stage {stage}")
        return True
    meter.failures += 1
    return False


def fixture_reviews() -> list[list[tuple[str, str]]]:
    """Two harness-check reviews: each is two headline calls and one setup call."""
    reviews = []
    for i in (0, 2):
        calls = [("headline_triage", f"Is this headline about a specific crypto asset? Answer yes or no.\n{h}")
                 for h in HEADLINE_FIXTURES[i: i + 2]]
        calls.append(("setup_choice", SETUP_FIXTURE))
        reviews.append(calls)
    return reviews


def production_reviews(evidence: dict[str, Any]) -> list[list[tuple[str, str]]]:
    """Production-sized reviews from real evidence, built with the production prompt builders.
    evidence = {"headlines": [[url, title], ...] (max 20), "setups": [[symbol, [setup, ...]], ...]}.
    One review = one NEWS triage call (all headlines in one request) + one STRATEGIST call per symbol."""
    sys.path.insert(0, str(ROOT / "src"))
    from trading_ai.pipeline import ai_stages

    headlines = [(str(u), str(t)) for u, t in evidence.get("headlines", [])][: ai_stages.MAX_HEADLINES]
    triage_user = json.dumps({"items": [{"url": u, "title": t} for u, t in headlines]}, allow_nan=False, sort_keys=True)
    reviews = []
    for _symbol, detected in evidence.get("setups", []):
        setup_user = json.dumps({"detected_setups": list(detected)}, sort_keys=True)
        reviews.append([
            ("news_triage", f"{ai_stages.NEWS_SYSTEM}\n\n{triage_user}"),
            ("setup_choice", f"{ai_stages.STRATEGY_SYSTEM}\n\n{setup_user}"),
        ])
    return reviews


async def measure(
    key: str,
    client: httpx.AsyncClient,
    sleep: Callable[[float], Awaitable[None]] = _sleep,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure reviews in order until done or a cap is reached. Tokens are counted per stage, retries included."""
    meter = Meter()
    reviews = production_reviews(evidence) if evidence is not None else fixture_reviews()
    reviews_done = 0
    review_tokens: list[int] = []
    try:
        for calls in reviews:
            before = meter.tokens
            ok = True
            for stage, prompt in calls:
                ok = await _send(client, key, stage, prompt, meter, sleep) and ok
            if ok:
                reviews_done += 1
                review_tokens.append(meter.tokens - before)
    except CapReached:
        pass
    mean = (sum(review_tokens) / len(review_tokens)) if review_tokens else None
    return {
        "model": MODEL,
        "mode": "production_evidence" if evidence is not None else "fixture_harness_check",
        "news_label": (evidence or {}).get("news_label", "fixture prompts, no real news"),
        "caps": {"total_tokens": TOKEN_CAP, "requests": REQUEST_CAP},
        "tokens_used": meter.tokens,
        "requests_used": meter.requests,
        "retries": meter.retries,
        "failures": meter.failures,
        "stopped_by_cap": meter.stopped_by_cap,
        "per_stage_tokens": meter.per_stage,
        "per_stage_calls": meter.per_stage_calls,
        "complete_reviews_measured": reviews_done,
        "tokens_per_complete_review_mean": mean,
        "completions_saved": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Groq token measurement (capped).")
    parser.add_argument("--out", required=True, type=Path, help="where to write the JSON report")
    parser.add_argument("--evidence", type=Path, default=None, help="JSON with real headlines and detected setups")
    args = parser.parse_args(argv)
    key = os.environ.get(KEY_ENV, "")
    if not key:
        print(f"{KEY_ENV} is not set in this terminal. See STAGE3_DESIGN.md for the secure commands.", file=sys.stderr)
        return 2
    evidence = json.loads(args.evidence.read_text(encoding="utf-8")) if args.evidence else None
    import asyncio

    async def _run() -> dict[str, Any]:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            return await measure(key, client, evidence=evidence)

    report = asyncio.run(_run())
    report["measured_at_unix"] = int(time.time())
    if key in json.dumps(report):  # the key must never reach the file
        print("internal error: refusing to write a report that contains the key", file=sys.stderr)
        return 3
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(f"mode={report['mode']} tokens={report['tokens_used']} of {TOKEN_CAP}; "
          f"requests={report['requests_used']} of {REQUEST_CAP}; reviews={report['complete_reviews_measured']}")
    print(f"report written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

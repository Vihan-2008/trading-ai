"""Gemini measurement for SKEPTIC. Fixture inputs only. Hard cap: 10 requests in total (including the model check).

Key: read from the environment variable GEMINI_MEASURE_KEY if set in this terminal, otherwise typed at a HIDDEN prompt
(getpass: nothing is echoed). Never written to a file, never printed, never in the report.
Request 1 is an authenticated models.list call, which verifies the model name against the live API.
The remaining requests send fixture reviews to that model. Completions are not saved.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

MAX_REQUESTS = 10
ROOT = Path(__file__).resolve().parents[1]
MODEL = "gemini-3.6-flash"  # Stable on the official models page (checked 2026-11-09); the live list check confirms it
BASE = "https://generativelanguage.googleapis.com/v1beta"
KEY_ENV = "GEMINI_MEASURE_KEY"
FIXTURE_PROMPT = (
    "Review this FIXTURE trade for risk. Reply with one JSON object: "
    '{"verdict": "approve" | "reject" | "needs_data", "reason": "<one sentence>"}. '
    "Fixture numbers: entry 100.0, stop 98.5, target 105.0, notional 500, volume ratio 2.1, news: none."
)


class Budget:
    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.used = 0

    def take(self) -> bool:
        if self.used >= self.cap:
            return False
        self.used += 1
        return True


def get_key(argv_key: str | None) -> str:
    key = os.environ.get(KEY_ENV, "") or (argv_key or "")
    if key:
        return key
    if not sys.stdin.isatty():
        raise SystemExit("no key: set GEMINI_MEASURE_KEY in this terminal or run interactively")
    return getpass.getpass("Gemini API key (hidden, not stored): ").strip()


def production_prompts(evidence: dict[str, Any]) -> list[tuple[str, str]]:
    """SKEPTIC prompts built by the PRODUCTION builder (pipeline/skeptic.py) from real evidence cases."""
    sys.path.insert(0, str(ROOT / "src"))
    from trading_ai.pipeline import skeptic

    out = []
    for case in evidence.get("skeptic_cases", []):
        ev = skeptic.Evidence(
            symbol=str(case["symbol"]), setup=str(case["setup"]), last_close=float(case["last_close"]),
            atr=float(case["atr"]), volume_ratio=float(case["volume_ratio"]), rsi=float(case["rsi"]),
            entry=float(case["entry"]), stop=float(case["stop"]), target=float(case["target"]),
            horizon_hours=float(case["horizon_hours"]), notional=float(case["notional"]),
            headlines=tuple((str(a), str(b), str(c)) for a, b, c in case.get("headlines", [])),
            news_level=str(case["news_level"]))
        system, user = skeptic.build_messages(ev)
        out.append((system, user))
    return out


def measure(key: str, client: httpx.Client, model: str = MODEL, sleep: Any = time.sleep,
            prompts: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    budget = Budget(MAX_REQUESTS)
    report: dict[str, Any] = {"model_requested": model, "cap_requests": MAX_REQUESTS, "fixture_inputs_only": True,
                              "completions_saved": False, "retries": 0, "failures": 0, "model_check": None,
                              "tokens": 0, "calls": 0, "stopped_by_cap": False, "model_listed": False}
    headers = {"x-goog-api-key": key}
    budget.take()  # request 1: the authenticated model list
    resp = client.get(f"{BASE}/models", headers=headers, timeout=30)
    if resp.status_code != 200:
        report["failures"] += 1
        report["model_check"] = f"models.list HTTP {resp.status_code}"
        report["requests_used"] = budget.used
        return report
    names = {str(m.get("name", "")).removeprefix("models/") for m in resp.json().get("models", [])}
    report["model_listed"] = model in names
    report["model_check"] = "listed" if model in names else "NOT listed (model name needs correcting before use)"
    if model not in names:
        report["requests_used"] = budget.used
        return report
    work = prompts if prompts else [("", FIXTURE_PROMPT)] * 3  # fixture: a harness check only
    report["mode"] = "production_skeptic" if prompts else "fixture_harness_check"
    report["fixture_inputs_only"] = not prompts
    for system, user in work:
        if not budget.take():
            report["stopped_by_cap"] = True
            break
        text = (system + "\n\n" + user) if system else user
        body = {"contents": [{"parts": [{"text": text}]}],
                "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 120}}
        url = f"{BASE}/models/{model}:generateContent"
        resp = client.post(url, headers=headers, json=body, timeout=30)
        if resp.status_code in (429, 500, 503) and budget.take():
            report["retries"] += 1
            sleep(2.0)
            resp = client.post(url, headers=headers, json=body, timeout=30)
        if resp.status_code != 200:
            report["failures"] += 1
            continue
        usage = resp.json().get("usageMetadata", {})
        report["tokens"] += int(usage.get("totalTokenCount", 0))
        report["calls"] += 1
    report["requests_used"] = budget.used
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gemini measurement, 10 requests maximum.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--evidence", type=Path, default=None, help="evidence JSON with skeptic_cases")
    args = parser.parse_args(argv)
    key = get_key(None)
    prompts = None
    label = "fixture prompts, no real news"
    if args.evidence:
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        prompts = production_prompts(evidence)
        label = str(evidence.get("news_label", "unlabelled evidence"))
    with httpx.Client(follow_redirects=False) as client:
        report = measure(key, client, prompts=prompts)
    report["measured_at_unix"] = int(time.time())
    report["news_label"] = label
    if key and key in json.dumps(report):
        print("internal error: refusing to write a report that contains the key", file=sys.stderr)
        return 3
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(f"model check: {report['model_check']}; requests used: {report.get('requests_used', 0)} of {MAX_REQUESTS}; "
          f"tokens: {report['tokens']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

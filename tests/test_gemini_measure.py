"""Gemini measurement harness, offline. Transport is mocked; no request leaves this machine and no key is used."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("gemini_measure", ROOT / "scripts" / "gemini_measure.py")
assert _spec is not None and _spec.loader is not None
gm = importlib.util.module_from_spec(_spec)
sys.modules["gemini_measure"] = gm
_spec.loader.exec_module(gm)

FAKE_KEY = "AIzaSyFAKEKEYFORTESTS1234"


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _models(names: list[str]) -> httpx.Response:
    return httpx.Response(200, json={"models": [{"name": f"models/{n}"} for n in names]})


def _gen(tokens: int) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                                     "usageMetadata": {"totalTokenCount": tokens}})


def test_listed_model_gets_three_fixture_reviews_and_the_key_stays_out_of_urls() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/models"):
            return _models([gm.MODEL])
        return _gen(300)

    report = gm.measure(FAKE_KEY, _client(handler))
    assert report["model_check"] == "listed" and report["calls"] == 3 and report["tokens"] == 900
    assert report["requests_used"] == 4 and report["requests_used"] <= gm.MAX_REQUESTS
    assert all(FAKE_KEY not in str(r.url) for r in seen)
    assert all(r.headers["x-goog-api-key"] == FAKE_KEY for r in seen)
    assert FAKE_KEY not in json.dumps(report)


def test_missing_model_stops_before_any_generation_call() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _models(["gemini-2.5-flash"])

    report = gm.measure(FAKE_KEY, _client(handler))
    assert report["model_listed"] is False and "NOT listed" in report["model_check"]
    assert report["calls"] == 0 and len(calls) == 1


def test_cap_is_never_exceeded_even_when_every_call_is_refused() -> None:
    count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        count["n"] += 1
        if request.url.path.endswith("/models"):
            return _models([gm.MODEL])
        return httpx.Response(503)

    report = gm.measure(FAKE_KEY, _client(handler), sleep=lambda s: None)
    assert count["n"] <= gm.MAX_REQUESTS and report["requests_used"] <= gm.MAX_REQUESTS
    assert report["failures"] >= 1 and report["retries"] >= 1


def test_key_from_environment_is_used_without_prompting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gm.KEY_ENV, FAKE_KEY)
    assert gm.get_key(None) == FAKE_KEY


def test_no_key_and_no_terminal_exits_without_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(gm.KEY_ENV, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit):
        gm.get_key(None)


def test_model_name_in_the_script_is_the_stable_one_documented() -> None:
    assert gm.MODEL == "gemini-3.6-flash"

"""Groq measurement harness, offline. The transport is mocked; no request leaves this machine and no key is used."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("groq_measure", ROOT / "scripts" / "groq_measure.py")
assert _spec is not None and _spec.loader is not None
gm = importlib.util.module_from_spec(_spec)
sys.modules["groq_measure"] = gm  # dataclasses looks the module up by name while it loads
_spec.loader.exec_module(gm)

FAKE_KEY = "gsk_FAKEKEYFORTESTS1"


async def _no_sleep(seconds: float) -> None:
    return None


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ok(tokens: int) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "NONE"}}],
                                     "usage": {"total_tokens": tokens}})


async def test_only_the_approved_model_is_ever_requested() -> None:
    models: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        models.add(json.loads(request.content)["model"])
        return _ok(100)

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep)
    assert models == {"openai/gpt-oss-20b"}
    assert report["model"] == "openai/gpt-oss-20b"
    assert report["complete_reviews_measured"] == 2
    assert report["per_stage_calls"] == {"headline_triage": 4, "setup_choice": 2}


async def test_realistic_usage_never_passes_the_token_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][0]["content"]
        return _ok(gm.estimate_tokens(prompt) + 60)  # prompt-sized input plus a short completion

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep)
    assert report["tokens_used"] <= gm.TOKEN_CAP
    assert report["requests_used"] <= gm.REQUEST_CAP
    assert report["stopped_by_cap"] is False  # fixture set is far below the cap


async def test_reaching_the_cap_stops_all_further_requests() -> None:
    sent = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return _ok(14_000)  # unrealistically large, to exercise the post-response stop

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep)
    assert report["stopped_by_cap"] is True
    assert sent == report["requests_used"] == 3  # 14,000 x 3 crosses the cap; nothing is sent after that


async def test_request_cap_is_never_exceeded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)  # every call is refused, so every call is a retry

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep)
    assert report["requests_used"] <= gm.REQUEST_CAP
    assert report["failures"] >= 1


async def test_a_single_429_is_retried_once_and_counted() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429) if calls["n"] == 1 else _ok(120)

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep)
    assert report["retries"] == 1
    assert report["tokens_used"] > 0


async def test_report_never_contains_the_key_or_completions(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(50)

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep)
    text = json.dumps(report)
    assert FAKE_KEY not in text
    assert report["completions_saved"] is False and report["mode"] == "fixture_harness_check"


def test_missing_key_exits_without_any_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv(gm.KEY_ENV, raising=False)
    code = gm.main(["--out", str(tmp_path / "r.json")])
    assert code == 2
    assert not (tmp_path / "r.json").exists()
    assert "not set" in capsys.readouterr().err


def test_key_comes_only_from_the_environment_and_no_key_file_is_read() -> None:
    source = (ROOT / "scripts" / "groq_measure.py").read_text(encoding="utf-8")
    assert 'os.environ.get(KEY_ENV' in source
    assert "dotenv" not in source and '".env"' not in source and "'.env'" not in source  # no key file is read
    assert "KEY_ENV" in source and source.count("os.environ") == 1


async def test_production_mode_uses_the_production_prompt_builders() -> None:
    from trading_ai.pipeline import ai_stages

    evidence = {"headlines": [[f"https://news{i}.example.com/a", f"Solana crypto story {i}"] for i in range(20)],
                "setups": [["SOL/USD", ["volume_breakout"]], ["ETH/USD", ["trend_pullback"]]]}
    reviews = gm.production_reviews(evidence)
    assert len(reviews) == 2 and len(reviews[0]) == 2
    assert reviews[0][0][1].startswith(ai_stages.NEWS_SYSTEM)  # the real NEWS system prompt is measured
    assert reviews[0][1][1].startswith(ai_stages.STRATEGY_SYSTEM)  # the real STRATEGIST system prompt is measured

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(900)

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep, evidence=evidence)
    assert report["mode"] == "production_evidence" and report["complete_reviews_measured"] == 2
    assert report["per_stage_calls"] == {"news_triage": 2, "setup_choice": 2}
    assert report["requests_used"] <= gm.REQUEST_CAP and report["tokens_used"] <= gm.TOKEN_CAP


async def test_report_carries_the_delayed_news_label() -> None:
    evidence = {"news_label": "DELAYED-NEWS MEASUREMENT: test", "headlines": [["https://a.example.com/1", "t"]],
                "setups": [["SOL/USD", ["trend_pullback"]]]}

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(400)

    async with _client(handler) as c:
        report = await gm.measure(FAKE_KEY, c, sleep=_no_sleep, evidence=evidence)
    assert report["news_label"].startswith("DELAYED-NEWS MEASUREMENT")

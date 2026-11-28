"""Daily AI ceilings set from the delayed-news measurement (design R12), enforced BEFORE each call:

  * SKEPTIC (Gemini): request and token caps in the shared budget file; a refused call makes no HTTP request and is
    a needs_data, never an approval; real token counts replace the estimate;
  * pipeline Groq: separate daily ceilings for STRATEGIST choices and NEWS triage; a refused STRATEGIST call is an
    `unavailable` outcome (no trade) and a refused triage demotes nothing.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from trading_ai.core.config import load_app_config
from trading_ai.llm.budget_store import SharedBudget
from trading_ai.pipeline import news_sources, skeptic
from trading_ai.pipeline.service import PipelineService

from .test_news_rules import NOW, _live, _pipe, _Src

ROOT = Path(__file__).resolve().parents[1]
FAKE_KEY = "AIzaSyFAKEKEYFORTESTS1234"  # gitleaks:allow (made-up placeholder)


def _ok(tokens: int = 900) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"verdict": "reject"}'}]}}],
                                     "usageMetadata": {"totalTokenCount": tokens}})


async def test_gemini_cap_refuses_before_any_request(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return _ok()

    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=httpx.MockTransport(handler), budget=budget,
                                cap_requests=2, cap_tokens=100_000)
    await rv.complete("s", "u")
    await rv.complete("s", "u")
    with pytest.raises(skeptic.ReviewerError, match="budget exhausted"):
        await rv.complete("s", "u")
    assert len(sent) == 2  # the third call never left the machine
    assert budget.usage("gemini") == (1800, 2)  # real token counts, not estimates
    await rv.aclose()
    budget.close()


async def test_gemini_token_cap_and_refusal_is_never_an_approval(tmp_path: Path) -> None:
    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=httpx.MockTransport(lambda r: _ok()), budget=budget,
                                cap_requests=60, cap_tokens=10)  # below one call's estimate
    ev = skeptic.Evidence(symbol="SOL/USD", setup="trend_pullback", last_close=110.0, atr=6.0, volume_ratio=1.5,
                          rsi=55.0, entry=110.0, stop=98.0, target=140.0, horizon_hours=24.0, notional=1500.0,
                          headlines=(), news_level="none")
    result = await skeptic.review(rv, ev)
    assert result.verdict == "needs_data" and result.source == "unavailable"
    assert budget.usage("gemini") == (0, 0)
    await rv.aclose()
    budget.close()


async def test_a_failed_gemini_attempt_still_counts(tmp_path: Path) -> None:
    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=httpx.MockTransport(lambda r: httpx.Response(429)),
                                budget=budget, cap_requests=60, cap_tokens=100_000, retry_delay_s=0)
    with pytest.raises(skeptic.ReviewerError):
        await rv.complete("s", "u")
    tokens, requests = budget.usage("gemini")
    assert requests == 2 and tokens > 0  # first attempt + one retry; estimates kept: errs on counting more
    await rv.aclose()
    budget.close()


class _CountingLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, system: str, user: str) -> Any:
        self.calls += 1
        if "detected_setups" in user:
            return {"setup": "trend_pullback", "reason": "fixture"}
        return {"labels": []}


async def _cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, llm: Any, gate: Any) -> Any:
    from trading_ai.pipeline import risk_manager as rm
    from trading_ai.pipeline import runner
    from trading_ai.pipeline.scout_chart import Setup
    from trading_ai.pipeline.universe import Member

    monkeypatch.setattr(runner, "scout", lambda sym, c: [])
    monkeypatch.setattr(runner, "chart", lambda sym, c: Setup(sym, "trend_pullback", 110.0, 6.0, "fixture"))
    pipe = _pipe(tmp_path)
    news_sources.store(pipe, [news_sources.Article("alphavantage", "https://a.example.com/1",
                                                   "Solana crypto network upgrade goes live", "a.example.com",
                                                   NOW - 600, "SOL/USD", False)], NOW)
    member = Member(pair="SOL/USD", altname="SOLUSD", status="online", tier="A", eligible=True, reasons=(),
                    shadow_only=False)
    summary = await runner.cycle(
        pipe, mode="shadow", live_db_path=str(_live(tmp_path)), members=[member], candles=_Src(), books=_Src(),
        news_http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
        prices={}, caps=rm.Caps(), taker_fee=0.008, llm=llm, ai_gate=gate, alt_news_ok=True, now=lambda: NOW)
    return pipe, summary


async def test_strategist_and_triage_ceilings_block_the_calls(tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    llm = _CountingLLM()
    asked: list[str] = []

    def closed(kind: str) -> bool:
        asked.append(kind)
        return False

    pipe, summary = await _cycle(tmp_path, monkeypatch, llm, closed)
    assert llm.calls == 0 and asked == ["triage", "review"]
    assert summary.outcomes == {"unavailable": 1}
    rows = [json.loads(p) for (p,) in pipe.execute("SELECT payload FROM decision_journal")]
    assert {"skipped": "daily triage ceiling reached"} in rows
    assert any(r.get("reason") == "daily STRATEGIST ceiling reached" for r in rows)
    pipe.close()


async def test_open_ceilings_let_the_calls_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    llm = _CountingLLM()
    pipe, summary = await _cycle(tmp_path, monkeypatch, llm, lambda kind: True)
    assert llm.calls == 2  # one triage, one STRATEGIST choice
    assert "unavailable" not in summary.outcomes
    pipe.close()


def test_service_gate_counts_per_kind_per_day(tmp_path: Path) -> None:
    cfg = load_app_config(ROOT / "config" / "app.yaml").pipeline.model_copy(
        update={"groq_reviews_per_day": 2, "groq_triage_per_day": 1})
    svc = PipelineService.__new__(PipelineService)  # only the gate is under test; no network objects are built
    svc.cfg = cfg
    svc.ai_budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    assert [svc._ai_gate("review") for _ in range(3)] == [True, True, False]
    assert [svc._ai_gate("triage") for _ in range(2)] == [True, False]
    assert svc.ai_budget.usage("groq") == (0, 0)  # the provider-wide counter is untouched by the pipeline gate
    svc.ai_budget.close()


def test_configured_ceilings_match_the_measured_budget() -> None:
    p = load_app_config(ROOT / "config" / "app.yaml").pipeline
    assert (p.groq_reviews_per_day, p.groq_triage_per_day) == (40, 12)
    assert (p.gemini_requests_per_day, p.gemini_daily_token_budget) == (60, 100_000)


def test_gemini_report_is_not_labelled_fixture_in_production_mode() -> None:
    spec = importlib.util.spec_from_file_location("gemini_measure", ROOT / "scripts" / "gemini_measure.py")
    assert spec is not None and spec.loader is not None
    gm = importlib.util.module_from_spec(spec)
    sys.modules["gemini_measure"] = gm
    spec.loader.exec_module(gm)

    def handler(r: httpx.Request) -> httpx.Response:
        if r.method == "GET":
            return httpx.Response(200, json={"models": [{"name": f"models/{gm.MODEL}"}]})
        return _ok(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        prod = gm.measure(FAKE_KEY, client, prompts=[("s", "u")], sleep=lambda s: None)
        fixture = gm.measure(FAKE_KEY, client, sleep=lambda s: None)
    assert prod["mode"] == "production_skeptic" and prod["fixture_inputs_only"] is False
    assert fixture["mode"] == "fixture_harness_check" and fixture["fixture_inputs_only"] is True


# One Gemini retry, inside the same daily caps (design R13).

def _ev() -> skeptic.Evidence:
    return skeptic.Evidence(symbol="SOL/USD", setup="trend_pullback", last_close=110.0, atr=6.0, volume_ratio=1.5,
                            rsi=55.0, entry=110.0, stop=98.0, target=140.0, horizon_hours=24.0, notional=1500.0,
                            headlines=(), news_level="none")


def _approve() -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"verdict": "approve", '
                                                                             '"reason": "fine"}'}]}}],
                                     "usageMetadata": {"totalTokenCount": 700}})


def _sequence(*responses: Any) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    sent: list[httpx.Request] = []
    queue = list(responses)

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return httpx.MockTransport(handler), sent


@pytest.mark.parametrize("first", [httpx.Response(429), httpx.Response(503), httpx.ConnectError("reset")])
async def test_one_retry_after_a_transient_failure_counts_both_attempts(tmp_path: Path, first: Any) -> None:
    transport, sent = _sequence(first, _approve())
    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=transport, budget=budget, cap_requests=60, cap_tokens=100_000,
                                retry_delay_s=0)
    result = await skeptic.review(rv, _ev())
    assert result.verdict == "approve" and result.source == "model"  # only a model answer can ever approve
    assert len(sent) == 2
    tokens, requests = budget.usage("gemini")
    assert requests == 2 and tokens > 700  # failed attempt keeps its estimate; the success counts its real 700
    await rv.aclose()
    budget.close()


async def test_a_refused_retry_is_needs_data_and_sends_nothing_more(tmp_path: Path) -> None:
    transport, sent = _sequence(httpx.Response(429), _approve())
    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=transport, budget=budget, cap_requests=1, cap_tokens=100_000,
                                retry_delay_s=0)  # room for the first attempt only
    result = await skeptic.review(rv, _ev())
    assert result.verdict == "needs_data" and result.source == "unavailable"
    assert len(sent) == 1  # the approving answer queued for a retry was never requested
    assert budget.usage("gemini")[1] == 1
    ok, why = skeptic.final_gate(True, result)
    assert ok is False and "needs_data" in why
    await rv.aclose()
    budget.close()


async def test_a_failed_retry_is_needs_data_and_both_attempts_count(tmp_path: Path) -> None:
    transport, sent = _sequence(httpx.Response(429), httpx.Response(500))
    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=transport, budget=budget, cap_requests=60, cap_tokens=100_000,
                                retry_delay_s=0)
    result = await skeptic.review(rv, _ev())
    assert result.verdict == "needs_data" and result.source == "unavailable"
    assert len(sent) == 2 and budget.usage("gemini")[1] == 2
    assert skeptic.final_gate(True, result)[0] is False
    await rv.aclose()
    budget.close()


async def test_a_token_cap_refuses_the_retry(tmp_path: Path) -> None:
    from trading_ai.llm.budget_store import estimate_tokens

    system, user = skeptic.build_messages(_ev())
    one = estimate_tokens(system, user)
    transport, sent = _sequence(httpx.Response(503), _approve())
    budget = SharedBudget(str(tmp_path / "llm_budget.db"))
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=transport, budget=budget, cap_requests=60,
                                cap_tokens=one + one // 2, retry_delay_s=0)  # one estimate fits, two do not
    result = await skeptic.review(rv, _ev())
    assert result.verdict == "needs_data" and len(sent) == 1
    await rv.aclose()
    budget.close()


async def test_a_non_transient_error_is_not_retried(tmp_path: Path) -> None:
    transport, sent = _sequence(httpx.Response(400), _approve())
    rv = skeptic.GeminiReviewer(FAKE_KEY, transport=transport, retry_delay_s=0)
    result = await skeptic.review(rv, _ev())
    assert result.verdict == "needs_data" and len(sent) == 1
    await rv.aclose()

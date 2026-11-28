"""The live news test script, offline: correct metrics, plain verdicts, and never a key in the report."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("news_live_test", ROOT / "scripts" / "news_live_test.py")
assert _spec is not None and _spec.loader is not None
nlt = importlib.util.module_from_spec(_spec)
sys.modules["news_live_test"] = nlt
_spec.loader.exec_module(nlt)

KEY = "LIVETESTKEY0123456789"  # gitleaks:allow (made-up placeholder for offline tests)


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, handler: object) -> dict:
    monkeypatch.setenv(nlt.ENV[source], KEY)
    out = tmp_path / "r.json"
    code = nlt.main(["--source", source, "--out", str(out)], transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert KEY not in text
    return json.loads(text)


def test_alpha_premium_message_is_reported_plainly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = _run(tmp_path, monkeypatch, "alpha", lambda r: httpx.Response(200, json={
        "Information": f"This is a premium endpoint. Your key {KEY} is not on a premium plan."}))
    assert report["ok"] is False
    assert report["news_sentiment_on_free_key"] == "plan or quota limit (likely premium-only)"
    assert report["quota_used_in_this_test"] == 1


def test_alpha_success_reports_freshness_and_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    when = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - 600))
    report = _run(tmp_path, monkeypatch, "alpha", lambda r: httpx.Response(200, json={"feed": [
        {"title": "Bitcoin price rallies on ETF inflows", "url": "https://a.example.com/1", "time_published": when,
         "ticker_sentiment": [{"ticker": "CRYPTO:BTC"}]}]}))
    assert report["ok"] is True and report["articles"] == 1 and report["coin_matched"] == 1
    assert report["fresh_catalyst_eligible"] == 1 and report["news_sentiment_on_free_key"] == "works"
    assert 9 <= report["newest_age_min"] <= 11


def test_newsdata_items_are_reported_as_delayed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 13 * 3600))
    report = _run(tmp_path, monkeypatch, "newsdata", lambda r: httpx.Response(200, json={
        "status": "success", "results": [{"title": "Solana network upgrade goes live", "link": "https://b.example.com/1",
                                          "pubDate": when, "coin": ["solana"]}]}))
    assert report["ok"] is True and report["delayed_items"] == 1 and report["fresh_catalyst_eligible"] == 0


def test_a_server_echoing_the_key_never_reaches_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"reset while fetching {request.url}")

    report = _run(tmp_path, monkeypatch, "newsdata", handler)
    assert report["ok"] is False and "ConnectError" in report["error"]


def test_no_key_and_no_terminal_exits_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(nlt.ENV["alpha"], raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit):
        nlt.get_key("alpha")

"""The GUI is static files served by the API: every referenced asset must load with the right type and the
CSP header, and the scripts must not use the HTML/eval sinks the CSP and the XSS rules forbid."""

from __future__ import annotations

import re
from pathlib import Path

import httpx

from trading_ai.api.app import STATIC_DIR, create_app
from trading_ai.api.v2 import V2Context
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.risk.limits import load_limits

ROOT = Path(__file__).resolve().parents[1]
TYPES = {".js": "javascript", ".css": "text/css", ".svg": "image/svg+xml"}


async def _budget() -> dict[str, object]:
    return {"day": {"spent": 0.0, "reserved": 0.0, "calls": 0, "searches": 0, "cap": 3.0},
            "month": {"spent": 0.0, "reserved": 0.0, "calls": 0, "searches": 0, "cap": 40.0},
            "per_decision_cap": 0.3, "exhausted": False}


def _app(sf: SessionFactory, cfg: AppConfig):  # type: ignore[no-untyped-def]
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest, budget_summary=_budget))


def _referenced_assets() -> set[str]:
    """Assets index.html links to, plus every module the scripts import, followed transitively."""
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    todo = set(re.findall(r'(?:src|href)="/static/([^"]+)"', page))
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        if name.endswith(".js"):
            js = (STATIC_DIR / name).read_text(encoding="utf-8")
            todo |= set(re.findall(r'from\s+"\./([\w.-]+\.js)"', js))
            todo |= set(re.findall(r'import\(\s*"/static/([\w.-]+\.js)"\s*\)', js))
    return seen


def test_index_references_its_assets() -> None:
    names = _referenced_assets()
    assert {"app.css", "dashboard.js", "app.js", "dom.js"} <= names
    for n in names:
        assert (STATIC_DIR / n).is_file(), f"index.html or a module references a missing file: {n}"


async def test_page_and_every_asset_served_with_type_and_csp(sf: SessionFactory, cfg: AppConfig) -> None:
    transport = httpx.ASGITransport(app=_app(sf, cfg))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert "default-src 'none'" in r.headers["content-security-policy"]
        assert not re.search(r"<script(?![^>]*\bsrc=)", r.text), "inline <script> would be blocked by CSP"
        assert "PAPER" in r.text
        for name in sorted(_referenced_assets()):
            a = await c.get(f"/static/{name}")
            assert a.status_code == 200, name
            assert TYPES[Path(name).suffix] in a.headers["content-type"], name
            assert "script-src 'self'" in a.headers["content-security-policy"], name
        # the GUI's first request works on an empty database
        ov = await c.get("/api/v2/overview")
        assert ov.status_code == 200 and ov.json()["setup_done"] is False


def test_scripts_use_no_html_or_eval_sinks() -> None:
    for js in STATIC_DIR.glob("*.js"):
        src = js.read_text(encoding="utf-8")
        assert not re.search(r"\.(inner|outer)HTML\s*=", src), f"{js.name} assigns HTML"
        assert "insertAdjacentHTML" not in src, js.name
        assert "document.write" not in src, js.name
        assert "eval(" not in src, js.name
        assert "new Function" not in src, js.name
        assert not re.search(r"set(Timeout|Interval)\(\s*['\"]", src), f"{js.name} passes a string to a timer"
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "innerHTML =" not in app_js


def test_no_external_resources() -> None:
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    # No externally LOADED resources (scripts, styles, images, icons). Plain <a> attribution links are
    # navigation, not loads, and must carry rel="noopener noreferrer nofollow".
    assert not re.search(r'src="https?://', page)
    assert not re.search(r'<link[^>]+href="https?://', page)
    for m in re.finditer(r'<a [^>]*href="https?://[^"]*"[^>]*>', page):
        assert 'rel="noopener noreferrer nofollow"' in m.group(0), m.group(0)
    assert "@import" not in css and "url(http" not in css
    for js in STATIC_DIR.glob("*.js"):
        src = js.read_text(encoding="utf-8")
        # Only same-origin fetches; external links are built by extLink with rel=noopener.
        assert not re.search(r"fetch\(\s*['\"`]https?://", src), js.name


def test_mutations_send_the_csrf_header_and_a_json_body() -> None:
    dom = (STATIC_DIR / "dom.js").read_text(encoding="utf-8")
    assert '"X-Trading-AI": "1"' in dom and '"Content-Type": "application/json"' in dom
    assert "JSON.stringify(body ?? {})" in dom

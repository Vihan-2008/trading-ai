"""Dashboard API hardening: input bounds, login on every route, nothing public except /healthz."""

from __future__ import annotations

import httpx
import pytest

from tests.test_api import _basic, _client
from trading_ai.api.app import create_app
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import FillRow, OrderIntent

PW = "correct-horse-battery"


async def _seed_fills(sf: SessionFactory, n: int) -> None:
    async with sf() as s:
        for i in range(n):
            it = OrderIntent(
                created_at=float(i),
                symbol="BTC/USD",
                target_weight=0.1,
                idempotency_key=f"k{i}",
                status="processed",
            )
            s.add(it)
            await s.flush()
            s.add(
                FillRow(
                    ts=float(i),
                    intent_id=it.id,
                    symbol="BTC/USD",
                    side="buy",
                    qty=1.0,
                    price=1.0,
                    notional=1.0,
                    fee=0.0,
                    slippage_bps=0.0,
                    realized_pnl=0.0,
                )
            )
        await s.commit()


@pytest.mark.parametrize("bad", ["-1", "0", "1001", "abc", "1.5"])
async def test_limit_out_of_range_is_rejected(sf: SessionFactory, bad: str) -> None:
    await _seed_fills(sf, 3)
    async with _client(create_app(sf)) as c:
        r = await c.get(f"/api/fills?limit={bad}")
    assert r.status_code == 422, f"limit={bad} should be rejected, got {r.status_code}"


async def test_limit_is_honoured(sf: SessionFactory) -> None:
    await _seed_fills(sf, 5)
    async with _client(create_app(sf)) as c:
        assert len((await c.get("/api/fills?limit=2")).json()) == 2
        assert len((await c.get("/api/fills")).json()) == 5  # default cap is not smaller


async def test_every_route_requires_login_except_healthz(sf: SessionFactory) -> None:
    app = create_app(sf, PW)
    paths = [
        "/",
        "/api/status",
        "/api/portfolio",
        "/api/fills",
        "/api/decisions",
        "/api/strategies",
        "/api/agents",
        "/api/incidents",
        "/api/summary",
        "/static/dashboard.js",
        "/docs",
        "/openapi.json",
        "/.env",
        "/.git/config",
        "/api/does-not-exist",
    ]
    async with _client(app) as c:
        for p in paths:
            r = await c.get(p)
            assert r.status_code == 401, f"{p} served without login ({r.status_code})"
        assert (await c.get("/healthz")).status_code == 200
        # a correct login is accepted on a real route
        ok = await c.get("/api/summary", headers=_basic("admin", PW))
        assert ok.status_code == 200


async def test_no_cors_is_granted_to_foreign_origins(sf: SessionFactory) -> None:
    async with _client(create_app(sf, PW)) as c:
        r = await c.get(
            "/api/summary",
            headers={**_basic("admin", PW), "Origin": "https://evil.example"},
        )
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


async def test_errors_do_not_expose_tracebacks(sf: SessionFactory, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import trading_ai.api.app as app_mod

    async def boom(s, starting_cash):  # type: ignore[no-untyped-def]
        raise RuntimeError("internal detail that must stay private")

    monkeypatch.setattr(app_mod, "build_summary", boom)
    transport = httpx.ASGITransport(app=create_app(sf), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/api/summary")
    assert r.status_code == 500
    body = r.text
    assert "Traceback" not in body and "internal detail" not in body


REQUIRED_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}


def _assert_headers(r: httpx.Response) -> None:
    for name, value in REQUIRED_HEADERS.items():
        assert r.headers.get(name) == value, f"{name} missing or wrong on {r.request.url.path}"
    csp = r.headers.get("content-security-policy", "")
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "script-src 'self'" in csp and "unsafe-eval" not in csp
    assert "permissions-policy" in r.headers


async def test_security_headers_on_every_kind_of_response(sf: SessionFactory) -> None:
    async with _client(create_app(sf, PW)) as c:
        _assert_headers(await c.get("/api/summary"))  # 401 login prompt
        _assert_headers(await c.get("/healthz"))
        ok = _basic("admin", PW)
        _assert_headers(await c.get("/", headers=ok))
        _assert_headers(await c.get("/api/summary", headers=ok))
        _assert_headers(await c.get("/static/dashboard.js", headers=ok))


async def test_dashboard_script_is_external_and_served_to_operator(sf: SessionFactory) -> None:
    import re

    async with _client(create_app(sf, PW)) as c:
        page = (await c.get("/", headers=_basic("admin", PW))).text
        js = await c.get("/static/dashboard.js", headers=_basic("admin", PW))
    assert not re.search(r"<script(?![^>]*\bsrc=)", page), "inline <script> would be blocked by CSP"
    assert '<script src="/static/dashboard.js"' in page
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]


def test_server_header_is_disabled_in_the_real_server() -> None:
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "trading_ai" / "cli.py").read_text(
        encoding="utf-8"
    )
    assert "server_header=False" in src


def _bad(pw: str = "wrong-password-guess") -> dict[str, str]:
    return _basic("admin", pw)


async def test_repeated_wrong_passwords_block_that_address(sf: SessionFactory) -> None:
    ip = {"X-Real-IP": "198.51.100.7"}  # honoured: the test peer is loopback, like Caddy
    async with _client(create_app(sf, PW)) as c:
        for _ in range(5):
            assert (await c.get("/api/summary", headers={**ip, **_bad()})).status_code == 401
        blocked = await c.get("/api/summary", headers={**ip, **_basic("admin", PW)})
        assert blocked.status_code == 429, "correct password must not bypass a block"
        assert int(blocked.headers["retry-after"]) > 0


async def test_other_addresses_are_not_blocked(sf: SessionFactory) -> None:
    async with _client(create_app(sf, PW)) as c:
        for _ in range(5):
            await c.get("/api/summary", headers={"X-Real-IP": "198.51.100.7", **_bad()})
        ok = await c.get(
            "/api/summary",
            headers={"X-Real-IP": "203.0.113.50", **_basic("admin", PW)},
        )
    assert ok.status_code == 200


async def test_successful_login_resets_the_failure_count(sf: SessionFactory) -> None:
    ip = {"X-Real-IP": "198.51.100.8"}
    async with _client(create_app(sf, PW)) as c:
        for _ in range(4):
            await c.get("/api/summary", headers={**ip, **_bad()})
        assert (await c.get("/api/summary", headers={**ip, **_basic("admin", PW)})).status_code == 200
        for _ in range(4):
            await c.get("/api/summary", headers={**ip, **_bad()})
        assert (await c.get("/api/summary", headers={**ip, **_basic("admin", PW)})).status_code == 200


async def test_plain_visits_without_credentials_are_never_counted(sf: SessionFactory) -> None:
    ip = {"X-Real-IP": "198.51.100.9"}
    async with _client(create_app(sf, PW)) as c:
        for _ in range(12):
            r = await c.get("/api/summary", headers=ip)
            assert r.status_code == 401  # a login prompt, not a lockout


async def test_failed_logins_are_logged_and_alerted_without_secrets(
    sf: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    secret = "SUPER-SECRET-PASSWORD-123"
    alerts: list[tuple[str, str, str]] = []

    async def hook(kind: str, severity: str, message: str) -> None:
        alerts.append((kind, severity, message))

    ip = {"X-Real-IP": "198.51.100.10"}
    caplog.set_level(logging.DEBUG)
    async with _client(create_app(sf, PW, on_alert=hook)) as c:
        for _ in range(5):
            await c.get("/api/summary", headers={**ip, **_bad(secret)})

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "dashboard login failed from 198.51.100.10" in text
    assert secret not in text and "admin" not in text, "credentials must never be logged"
    assert [a[0] for a in alerts] == ["login_blocked"]
    assert secret not in alerts[0][2]
    assert "198.51.100.10" in alerts[0][2]


async def test_incident_is_recorded_for_blocked_address(sf: SessionFactory) -> None:
    from sqlalchemy import select

    from trading_ai.core.models import Incident

    async with _client(create_app(sf, PW)) as c:
        for _ in range(5):
            await c.get("/api/summary", headers={"X-Real-IP": "198.51.100.11", **_bad()})
    async with sf() as s:
        kinds = [i.kind for i in (await s.execute(select(Incident))).scalars()]
    assert "login_blocked" in kinds


def test_forwarded_address_is_ignored_from_a_public_peer() -> None:
    from starlette.requests import Request

    from trading_ai.api.security import client_ip

    def req(peer: str, forwarded: str | None) -> Request:
        headers = [(b"x-real-ip", forwarded.encode())] if forwarded else []
        return Request({"type": "http", "headers": headers, "client": (peer, 1234)})

    assert client_ip(req("10.0.0.5", "198.51.100.1")) == "198.51.100.1"  # our proxy: trusted
    assert client_ip(req("8.8.8.8", "10.9.9.9")) == "8.8.8.8"  # public peer: spoofing ignored
    assert client_ip(req("10.0.0.5", "not-an-ip")) == "10.0.0.5"


def test_guard_blocks_then_releases_and_alerts_once_per_flood() -> None:
    from trading_ai.api.security import LoginGuard

    now = [0.0]
    g = LoginGuard(max_per_ip=3, max_global=4, window=100.0, block_for=100.0, clock=lambda: now[0])
    results = [g.record_failure("a") for _ in range(3)]
    assert results[-1].newly_blocked and g.retry_after("a") > 0
    assert g.record_failure("b").global_threshold_crossed is True  # 4th global failure
    assert g.record_failure("c").global_threshold_crossed is False  # only the crossing alerts
    now[0] = 101.0  # window and block have passed
    assert g.retry_after("a") == 0
    assert g.record_failure("a").newly_blocked is False  # old attempts aged out


async def test_login_works_with_an_argon2_hash_and_not_the_plain_password(
    sf: SessionFactory,
) -> None:
    from trading_ai.api.security import hash_password

    stored = hash_password(PW)
    assert stored.startswith("$argon2id$") and PW not in stored
    async with _client(create_app(sf, password_hash=stored)) as c:
        assert (await c.get("/api/summary", headers=_basic("admin", PW))).status_code == 200
        assert (await c.get("/api/summary", headers=_bad("nope-nope-nope"))).status_code == 401


async def test_wrong_username_is_rejected_even_with_the_right_password(sf: SessionFactory) -> None:
    from trading_ai.api.security import hash_password

    async with _client(create_app(sf, password_hash=hash_password(PW))) as c:
        r = await c.get("/api/summary", headers=_basic("someone-else", PW))
    assert r.status_code == 401


def test_malformed_hash_is_refused_at_startup() -> None:
    from trading_ai.api.security import PasswordChecker

    with pytest.raises(ValueError):
        PasswordChecker(password_hash="this-is-not-an-argon2-hash")


def test_successful_checks_are_cached_and_failures_are_not(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from trading_ai.api import security

    calls = {"n": 0}

    class CountingHasher:
        def __init__(self, inner):  # type: ignore[no-untyped-def]
            self._inner = inner

        def hash(self, pw):  # type: ignore[no-untyped-def]
            return self._inner.hash(pw)

        def verify(self, hash_, pw):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            return self._inner.verify(hash_, pw)

    checker = security.PasswordChecker(password_hash=security.hash_password(PW))
    monkeypatch.setattr(security, "_HASHER", CountingHasher(security._HASHER))
    assert checker.check(PW.encode()) and checker.check(PW.encode()) and checker.check(PW.encode())
    assert calls["n"] == 1, "a correct password should be verified once, then cached"
    assert not checker.check(b"wrong-guess-1234")
    assert not checker.check(b"wrong-guess-1234")
    assert calls["n"] == 3, "every wrong guess must pay the full Argon2 cost"


def test_hash_password_command_reads_stdin_only(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    import io

    from trading_ai.cli import main

    monkeypatch.setattr("sys.stdin", io.StringIO(PW + "\n"))
    assert main(["hash-password"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("$argon2id$") and PW not in out

    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert main(["hash-password"]) == 2


def test_base64_hash_setting_is_decoded_and_blank_means_unset() -> None:
    import base64

    from trading_ai.api.security import hash_password
    from trading_ai.cli import _dashboard_hash
    from trading_ai.core.settings import Settings

    stored = hash_password(PW)
    encoded = base64.b64encode(stored.encode()).decode()
    assert _dashboard_hash(Settings(_env_file=None, dashboard_password_hash_b64=encoded)) == stored
    assert _dashboard_hash(Settings(_env_file=None, dashboard_password_hash_b64="")) is None
    with pytest.raises(SystemExit):
        _dashboard_hash(Settings(_env_file=None, dashboard_password_hash_b64="!!!not base64"))


def test_backups_are_created_private() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "deploy"
    backup = (root / "backup.sh").read_text(encoding="utf-8")
    deploy = (root / "remote-deploy.sh").read_text(encoding="utf-8")
    setup = (root / "server-setup.sh").read_text(encoding="utf-8")
    assert "umask 077" in backup and "chmod 600" in backup
    assert "umask 077 && cd /opt/trading-ai && ./deploy/backup.sh" in deploy  # cron opens the log too
    assert "chmod 700 /opt/trading-ai/backups" in setup


def test_caddy_passes_the_real_client_address_and_security_headers() -> None:
    from pathlib import Path

    caddy = (Path(__file__).resolve().parents[1] / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "header_up X-Real-IP {remote_host}" in caddy
    assert "Strict-Transport-Security" in caddy and "X-Frame-Options DENY" in caddy


def test_deploy_restarts_caddy_so_config_changes_load() -> None:
    from pathlib import Path

    deploy = (Path(__file__).resolve().parents[1] / "deploy" / "remote-deploy.sh").read_text(
        encoding="utf-8"
    )
    # Without this, the X-Real-IP header is not sent and every lockout hits the proxy address.
    assert "docker compose restart web" in deploy

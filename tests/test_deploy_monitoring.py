"""Heartbeat ping: sent only after the public /healthz returns 200; the ping URL never printed."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "healthcheck-ping.sh"
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX sh")


class _Server:
    def __init__(self, healthz_status: int) -> None:
        self.pings = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    self.send_response(healthz_status)
                else:
                    outer.pings += 1
                    self.send_response(200)
                self.end_headers()

            def log_message(self, *a: object) -> None:  # quiet
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()


def _run(tmp_path: Path, healthz_status: int, with_ping: bool = True) -> tuple[subprocess.CompletedProcess[str], int]:
    server = _Server(healthz_status)
    try:
        env_file = tmp_path / ".env"
        lines = ["DOMAIN=example.test"]
        if with_ping:
            lines.append(f"HEALTHCHECKS_PING_URL=http://127.0.0.1:{server.port}/ping/SECRET-TOKEN-123")
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        env = {
            **os.environ,
            "ENV_FILE": str(env_file),
            "PUBLIC_HEALTHZ_URL": f"http://127.0.0.1:{server.port}/healthz",
        }
        result = subprocess.run([SH, str(SCRIPT)], capture_output=True, text=True, env=env, timeout=60)
        return result, server.pings
    finally:
        server.close()


def test_ping_sent_only_when_public_healthz_is_200(tmp_path: Path) -> None:
    result, pings = _run(tmp_path, healthz_status=200)
    assert result.returncode == 0 and pings == 1


def test_ping_withheld_when_public_site_returns_502(tmp_path: Path) -> None:
    result, pings = _run(tmp_path, healthz_status=502)
    assert result.returncode == 0 and pings == 0
    assert "ping withheld" in result.stdout


def test_ping_url_is_never_printed(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, healthz_status=200)
    assert "SECRET-TOKEN-123" not in result.stdout + result.stderr


def test_not_configured_means_no_network_and_no_error(tmp_path: Path) -> None:
    result, pings = _run(tmp_path, healthz_status=200, with_ping=False)
    assert result.returncode == 0 and pings == 0
    assert "not configured" in result.stdout


def test_proxy_waits_for_the_app_instead_of_returning_502() -> None:
    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "lb_try_duration 30s" in caddy and "lb_try_interval 1s" in caddy


def test_recovery_test_exists_and_cannot_touch_production() -> None:
    text = (ROOT / "deploy" / "verify-proxy-recovery.sh").read_text(encoding="utf-8")
    assert "proxyrecovery-" in text  # temporary names only
    assert "docker network create" in text and "docker rm -f" in text
    assert "trading-ai-app-1" not in text and "trading-ai-web-1" not in text
    assert "restarted during the test" in text  # checks that the proxy was not restarted


def test_base_and_proxy_images_are_pinned_and_zlib_is_upgraded() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.12-slim@sha256:" in dockerfile
    assert "--only-upgrade zlib1g" in dockerfile
    for name in ("docker-compose.yml", "docker-compose.small.yml"):
        assert "image: caddy:2@sha256:" in (ROOT / name).read_text(encoding="utf-8"), name


def test_heartbeat_is_installed_and_its_secret_is_allowed_through_update_env() -> None:
    deploy = (ROOT / "deploy" / "remote-deploy.sh").read_text(encoding="utf-8")
    assert "/etc/cron.d/trading-ai-healthcheck" in deploy and "healthcheck-ping.sh" in deploy
    assert "docker compose restart web" in deploy
    assert "HEALTHCHECKS_PING_URL" in (ROOT / "deploy" / "update-env.sh").read_text(encoding="utf-8")
    assert "HEALTHCHECKS_PING_URL" in (ROOT / "deploy" / "set-secrets.ps1").read_text(encoding="utf-8")

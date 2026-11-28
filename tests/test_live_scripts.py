"""deploy/live/install.sh and live.sh: static rules, and runs against stub commands (no Docker, nothing real touched).

The real install is typed by the owner on the server; these tests only prove the scripts' own logic: a dry run changes
nothing, nothing starts the executor, only `upgrade` builds, and the right compose files are used per database.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "deploy" / "live"
SH = shutil.which("sh")
REV = "0123456789abcdef0123456789abcdef01234567"


# ---------------------------------------------------------------- static rules
def test_live_scripts_are_executable_in_git() -> None:
    out = subprocess.run(["git", "ls-files", "-s", "deploy/live/*.sh"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.split("\n")
    modes = {line.split()[3]: line.split()[0] for line in out if line.strip()}
    assert set(modes) == {"deploy/live/install.sh", "deploy/live/live.sh"}
    assert all(m == "100755" for m in modes.values()), modes


def test_nothing_automated_runs_or_names_the_live_scripts() -> None:
    names = ("install.sh", "live.sh", "docker-compose.live")
    for f in ("deploy.ps1", "remote.ps1", "remote-deploy.sh", "update-env.sh", "set-secrets.ps1", "common.ps1",
              "backup.sh", "server-setup.sh"):
        text = (ROOT / "deploy" / f).read_text(encoding="utf-8")
        assert not any(n in text for n in names), f
    for f in (ROOT / "src").rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert not any(n in text for n in names), f
    for f in ("docker-compose.yml", "docker-compose.small.yml"):
        text = (ROOT / f).read_text(encoding="utf-8")
        assert "/etc/trading-ai" not in text and "/var/lib/trading-ai-live" not in text, f


def test_install_never_starts_the_executor_or_edits_the_limits() -> None:
    text = (LIVE / "install.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "say ")))
    assert not re.search(r"\bup\b\s+-d|compose[^\n]*\sup\b|\bstart\b", code)
    writes = [line for line in code.splitlines() if "live_limits.yaml" in line and not line.lstrip().startswith("if ")]
    assert writes == ['  run install -o root -g trading-live -m 0640 "$APP/config/live_limits.yaml" "$ETC/live_limits.yaml"']


def test_only_upgrade_builds() -> None:
    text = (LIVE / "live.sh").read_text(encoding="utf-8")
    assert "compose up -d --no-build live" in text and "compose up -d --no-build --force-recreate live" in text
    body = text[text.index('case "$cmd" in'):]
    branches = re.split(r"\n  (?=[a-z*]+\))", body)
    for b in branches:
        if " build" in b.replace("--no-build", ""):
            assert b.startswith("upgrade)"), b


def test_grants_match_the_tables_the_executor_touches() -> None:
    from trading_ai.core import models

    used: set[str] = set()
    for f in (ROOT / "src" / "trading_ai" / "live").rglob("*.py"):
        m = re.search(r"from trading_ai\.core\.models import \(?([^)]*?)\)?\n(?!\s)", f.read_text(encoding="utf-8"), re.S)
        if m:
            used |= {getattr(models, n.strip()).__tablename__ for n in m.group(1).replace("\n", ",").split(",")
                     if n.strip()}
    sql = (LIVE / "create-live-role.sql").read_text(encoding="utf-8")
    granted = set()
    for g in re.findall(r"GRANT [A-Z, ]+ ON ((?:\w+,\s*)*\w+) TO trading_live", sql):
        granted |= {t.strip() for t in g.split(",")}
    assert used <= granted, used - granted
    assert granted - {"DATABASE", "SCHEMA"} <= used | {"book_snapshots", "heartbeats"}, granted - used


def test_role_script_is_safe_to_rerun() -> None:
    sql = (LIVE / "create-live-role.sql").read_text(encoding="utf-8")
    assert "IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'trading_live')" in sql
    assert "PASSWORD" not in sql.split("$$;")[1]


# ---------------------------------------------------------------- runs against stubs
STUBS = {
    "id": 'echo 0\n',
    "getent": 'exit 1\n',
    "openssl": 'echo deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n',
    "install": 'echo "install $*" >> "$STUB_LOG"\n',
    "groupadd": 'echo "groupadd $*" >> "$STUB_LOG"\n',
    "docker": r'''echo "docker $*" >> "$STUB_LOG"
case "$*" in
  "compose config --services") printf 'app\nweb\n' ;;
  "compose ps -q app") echo abc123 ;;
  "volume inspect trading-ai_appdata") ;;
  inspect\ -f*) echo "trading-ai_appdata=/app/data " ;;
  "compose exec -T app stat -c %u /app/data/trading_ai.db") echo 10001 ;;
  "image inspect"*) [ -n "${STUB_NO_IMAGE:-}" ] && exit 1 ;;
esac
exit 0
''',
}


@pytest.fixture
def stubs(tmp_path: Path) -> dict[str, str]:
    if SH is None:
        pytest.skip("no POSIX sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        p = bin_dir / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
        p.chmod(0o755)
    app = tmp_path / "app"
    (app / "config").mkdir(parents=True)
    (app / "config" / "live_limits.yaml").write_text("markets: {}\n", encoding="utf-8")
    (app / "REVISION").write_text(REV + "\n", encoding="utf-8")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 975000 kB\nMemAvailable: 500000 kB\nSwapTotal: 0 kB\n", encoding="utf-8")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "TRADING_AI_DIR": str(app),
           "LIVE_ETC_DIR": str(tmp_path / "etc"), "LIVE_STATE_DIR": str(tmp_path / "state"),
           "LIVE_MEMINFO": str(meminfo), "STUB_LOG": str(tmp_path / "calls.log")}
    return env


def _sh(script: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([SH, str(LIVE / script), *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=60)


def _calls(env: dict[str, str]) -> str:
    p = Path(env["STUB_LOG"])
    return p.read_text(encoding="utf-8") if p.exists() else ""


def test_dry_run_on_sqlite_shows_every_step_and_changes_nothing(stubs: dict[str, str], tmp_path: Path) -> None:
    r = _sh("install.sh", stubs, "--dry-run")
    assert r.returncode == 0, r.stderr + r.stdout
    out = r.stdout
    assert "database: sqlite" in out and "code version: 0123456789ab" in out
    assert "would run: groupadd --gid 10002 trading-live" in out
    assert "would run: install -d -o 10002 -g 10002 -m 0770" in out
    assert "would write" in out and "live.env" in out
    assert "docker-compose.live.sqlite.yml build live" in out and "check-config" in out
    assert "Done. The executor is not running yet." in out
    assert not (tmp_path / "etc").exists() and not (tmp_path / "state").exists()
    calls = _calls(stubs)
    assert "groupadd" not in calls and "install " not in calls and " build" not in calls and " up" not in calls


def test_a_real_run_needs_a_terminal(stubs: dict[str, str]) -> None:
    r = _sh("install.sh", stubs)
    assert r.returncode == 1 and "interactive terminal" in r.stderr
    assert _calls(stubs) == ""


def test_dry_run_stops_on_a_wrong_owner_or_no_memory(stubs: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "meminfo").write_text("MemAvailable: 100000 kB\nSwapTotal: 0 kB\n", encoding="utf-8")
    r = _sh("install.sh", stubs, "--dry-run")
    assert r.returncode == 1 and "less than 150 MB" in r.stderr
    (tmp_path / "app" / "REVISION").write_text("$Format:%H$\n", encoding="utf-8")
    r = _sh("install.sh", stubs, "--dry-run")
    assert r.returncode == 1 and "REVISION holds no commit id" in r.stderr


def test_dry_run_refuses_a_live_env_for_the_other_database(stubs: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "live.env").write_text("LIVE_DATABASE_URL=postgresql+asyncpg://x@db/y\n", encoding="utf-8")
    r = _sh("install.sh", stubs, "--dry-run")
    assert r.returncode == 1 and "is for postgres but this server runs sqlite" in r.stderr


def test_live_sh_uses_the_installed_image_and_the_sqlite_overlay(stubs: dict[str, str], tmp_path: Path) -> None:
    r = _sh("live.sh", stubs, "up")
    assert r.returncode == 1 and "not installed yet" in r.stderr
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "deploy.env").write_text("LIVE_IMAGE_TAG=0123456789ab\nLIVE_DB_VARIANT=sqlite\n",
                                                 encoding="utf-8")
    assert _sh("live.sh", stubs, "up").returncode == 0
    assert _sh("live.sh", stubs, "cli", "set-sell-code", "all").returncode == 0
    calls = _calls(stubs).splitlines()
    assert any(c.endswith("docker-compose.live.sqlite.yml up -d --no-build live") for c in calls), calls
    assert any(c.endswith("exec live trading-ai-live set-sell-code all") for c in calls), calls
    assert not any(" build" in c.replace("--no-build", "") for c in calls), calls
    stubs["STUB_NO_IMAGE"] = "1"
    r = _sh("live.sh", stubs, "up")
    assert r.returncode == 1 and "live.sh upgrade" in r.stderr
    assert _sh("live.sh", stubs, "logs", "5; rm -rf /").returncode == 1
    assert _sh("live.sh", stubs, "frobnicate").returncode == 1


def test_live_sh_refuses_a_tampered_deploy_env(stubs: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "deploy.env").write_text("LIVE_IMAGE_TAG=$(reboot)\nLIVE_DB_VARIANT=sqlite\n", encoding="utf-8")
    r = _sh("live.sh", stubs, "up")
    assert r.returncode == 1 and "bad LIVE_IMAGE_TAG" in r.stderr

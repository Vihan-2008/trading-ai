"""deploy/backup.sh with a fake `docker`: it must never consume its caller's stdin, and a failed integrity check of
the copy must stop the backup.

Regression (2026-11-09): `docker compose exec` inside backup.sh read the rest of a calling script that was being fed
through stdin (`bash < script`), so the caller's remaining commands never ran. Nightly cron runs were unaffected.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "backup.sh"
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX sh")

# A docker stand-in that, like the real `docker compose exec`, reads ALL of its stdin.
FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$*" in
  "compose config --services") echo app ;;
  "compose exec -T app python -c"*) cat > /dev/null; exit "${FAKE_EXEC_CODE:-0}" ;;
  "compose cp app:/app/data/backup.db "*) cat > /dev/null; eval "last=\\${$#}"; echo SQLITE > "$last" ;;
  *) cat > /dev/null ;;
esac
"""


def _run(tmp_path: Path, exec_code: int = 0) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_bytes(FAKE_DOCKER.encode())
    fake.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "docker.log"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(log),
           "FAKE_EXEC_CODE": str(exec_code)}
    caller = f'cd "{work.as_posix()}"\nsh "{SCRIPT.as_posix()}"\necho "AFTER-BACKUP rc=$?"\n'
    result = subprocess.run([SH, "-s"], input=caller, capture_output=True, text=True, env=env, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


def test_backup_does_not_swallow_the_callers_script(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)
    assert "backup ok: backups/trading_ai-" in result.stdout, result.stderr
    assert "AFTER-BACKUP rc=0" in result.stdout  # the caller's next command still ran
    assert any(c.startswith("compose exec -T app python -c") for c in calls)
    assert any(c.startswith("compose cp app:/app/data/backup.db backups/") for c in calls)
    assert calls[-1] == "compose exec -T app rm -f /app/data/backup.db"
    assert len(list((tmp_path / "work" / "backups").glob("trading_ai-*.db"))) == 1


def test_a_failed_integrity_check_stops_the_backup(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, exec_code=1)
    assert "backup ok" not in result.stdout
    assert "AFTER-BACKUP rc=1" in result.stdout  # failure is reported to the caller, and the caller continues
    assert not any(c.startswith("compose cp") for c in calls)  # nothing copied out


def test_every_docker_call_reads_stdin_from_dev_null() -> None:
    lines = [ln for ln in SCRIPT.read_text(encoding="utf-8").splitlines()
             if "docker compose" in ln and not ln.lstrip().startswith("#")]
    assert lines and all("< /dev/null" in ln for ln in lines), lines


def test_the_copy_is_integrity_checked_before_it_leaves_the_container() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "pragma integrity_check" in text and "raise SystemExit" in text

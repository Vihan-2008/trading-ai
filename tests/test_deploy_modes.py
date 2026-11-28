"""Deploy scripts must stay executable in Git, and the deploy must set the mode itself. A lost mode broke the
healthcheck ping once; these tests make that a failing test instead of a surprise on the server."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_deploy_shell_script_is_executable_in_git() -> None:
    out = subprocess.run(["git", "ls-files", "-s", "deploy/*.sh"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.strip().splitlines()
    assert out, "no deploy scripts found in the index"
    modes = {line.split()[3]: line.split()[0] for line in out}
    assert all(mode == "100755" for mode in modes.values()), modes


def test_deploy_sets_the_mode_after_upload() -> None:
    text = (ROOT / "deploy" / "deploy.ps1").read_text(encoding="utf-8")
    assert "chmod +x /opt/trading-ai/deploy/*.sh" in text

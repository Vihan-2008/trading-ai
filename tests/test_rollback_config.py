"""Rollback compatibility: the pre-shadow image (commit a5df4fd) must be paired with a config it accepts.

The pre-shadow image's config model forbids unknown keys, so it REJECTS the current config/app.yaml (it has a
`pipeline:` section). A rollback that only swaps the image would crash-loop. These tests load the OLD commit's own
config code from Git and prove:
  * the committed rollback config (deploy/rollback/pre-shadow-app.yaml) is byte-identical to a5df4fd's app.yaml;
  * the old code accepts it;
  * the old code rejects the current app.yaml (the trap the rollback steps must avoid);
  * risk_limits.yaml is unchanged since a5df4fd, so the old image still accepts it.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PRE_SHADOW_COMMIT = "a5df4fd"
ROLLBACK_CONFIG = ROOT / "deploy" / "rollback" / "pre-shadow-app.yaml"


def _git_show(spec: str) -> bytes:
    done = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True)
    if done.returncode != 0:  # a public copy starts with fresh history: the old commits are not in it
        pytest.skip(f"{spec.split(':')[0]} is not in this clone's history")
    return done.stdout


@pytest.fixture(scope="module")
def old_config_module() -> types.ModuleType:
    """The config module exactly as the pre-shadow image has it (imports only yaml and pydantic)."""
    source = _git_show(f"{PRE_SHADOW_COMMIT}:src/trading_ai/core/config.py").decode("utf-8")
    module = types.ModuleType("pre_shadow_config")
    sys.modules["pre_shadow_config"] = module
    exec(compile(source, "pre_shadow_config.py", "exec"), module.__dict__)  # noqa: S102 - trusted repo history
    return module


def test_rollback_config_is_byte_identical_to_the_pre_shadow_commit() -> None:
    assert ROLLBACK_CONFIG.read_bytes() == _git_show(f"{PRE_SHADOW_COMMIT}:config/app.yaml")


def test_pre_shadow_code_accepts_the_rollback_config(old_config_module: types.ModuleType) -> None:
    cfg = old_config_module.load_app_config(ROLLBACK_CONFIG)
    assert cfg.execution.taker_fee_bps == 26  # rolling back also returns paper fees to the old regime


def test_pre_shadow_code_rejects_the_current_config(old_config_module: types.ModuleType) -> None:
    current = yaml.safe_load((ROOT / "config" / "app.yaml").read_text(encoding="utf-8"))
    assert "pipeline" in current
    with pytest.raises(Exception, match="pipeline"):
        old_config_module.AppConfig.model_validate(current)


def test_risk_limits_unchanged_since_the_pre_shadow_commit() -> None:
    assert (ROOT / "config" / "risk_limits.yaml").read_bytes() == \
        _git_show(f"{PRE_SHADOW_COMMIT}:config/risk_limits.yaml")

"""Config files must be found inside the container, where the package lives in site-packages, not in the source tree.

Regression (2026-11-09, Phase B step 4): the pipeline looked for shadow_risk_limits.yaml next to the installed package
(/usr/local/lib/python3.12/config/...) and crash-looped. Every config path must come from an environment variable
set in the Dockerfile, or be resolved next to APP_CONFIG_PATH.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from trading_ai.core import settings as settings_mod
from trading_ai.pipeline import fees

ROOT = Path(__file__).resolve().parents[1]


def _dockerfile_env() -> dict[str, str]:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    return dict(re.findall(r"\b([A-Z_]+)=([^\s\\]+)", text))


def test_every_config_path_setting_is_set_in_the_dockerfile() -> None:
    env = _dockerfile_env()
    config_dir = settings_mod.PROJECT_ROOT / "config"
    checked = 0
    for name, field in settings_mod.Settings.model_fields.items():
        default = field.default
        if isinstance(default, Path) and default.parent == config_dir:
            checked += 1
            key = name.upper()
            assert env.get(key) == f"/app/config/{default.name}", f"{key} missing or wrong in Dockerfile"
    assert checked >= 3  # app config, risk limits, shadow limits


def test_fee_schedule_is_found_next_to_app_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    shutil.copy(ROOT / "config" / fees.SCHEDULE_NAME, cfg_dir / fees.SCHEDULE_NAME)
    monkeypatch.setenv("APP_CONFIG_PATH", str(cfg_dir / "app.yaml"))
    assert fees.default_schedule_path() == cfg_dir / fees.SCHEDULE_NAME
    assert fees.load_schedule().tiers  # loads from the container-style location


def test_fee_schedule_falls_back_to_the_source_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_CONFIG_PATH", raising=False)
    assert fees.default_schedule_path() == fees.SCHEDULE_PATH


def test_no_other_package_relative_config_lookups() -> None:
    allowed = {ROOT / "src/trading_ai/core/settings.py", ROOT / "src/trading_ai/pipeline/fees.py"}
    offenders = []
    for path in (ROOT / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path not in allowed and re.search(r"parents\[\d\].*config", text):
            offenders.append(str(path))
    assert offenders == []

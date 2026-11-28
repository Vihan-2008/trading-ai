"""Whether a forecast may influence a decision, according to the offline evaluation.

The policy file is written by `scripts/kronos_eval.py` (default `data/kronos_eval/policy.json`).
Default is deny: a missing or unreadable file, or an (interval, horizon) not listed, means the
forecast is observational only. Investing mode never uses forecasts for decisions: a short-horizon
price forecast does not justify a long-term allocation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def load_policy(path: str | Path) -> dict[str, Any]:
    """Load the policy file. Returns {"error": reason} instead of raising."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"error": f"policy file not found: {p}"}
    except (OSError, ValueError) as exc:
        return {"error": f"policy file unreadable: {type(exc).__name__}"}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return {"error": "policy file has no entries list"}
    return data


def forecast_allowed(
    policy: dict[str, Any] | None,
    interval_min: int,
    horizon_steps: int,
    mode: str,
    model_id: str | None = None,
    model_revision: str | None = None,
) -> tuple[bool, str]:
    """(allowed, reason). If model_id/model_revision are given they must match the policy's model:
    an evaluation of one checkpoint never licenses another."""
    if mode == "investing":
        return False, "investing mode: forecasts are observational only"
    if mode != "trading":
        return False, f"unknown mode {mode!r}"
    if not policy:
        return False, "no evaluation policy"
    if "error" in policy:
        return False, str(policy["error"])
    model = policy.get("model") or {}
    if model_id is not None and model.get("model_id") != model_id:
        return False, f"policy was evaluated for {model.get('model_id')!r}, not {model_id!r}"
    if model_revision is not None and model.get("model_revision") != model_revision:
        return False, "policy was evaluated for a different model revision"
    for e in policy.get("entries", []):
        if not isinstance(e, dict):
            continue
        if e.get("interval_min") == interval_min and e.get("horizon_steps") == horizon_steps:
            if e.get("use_in_decisions") is True:
                return True, str(e.get("reason", "evaluation passed"))
            return False, "observational: " + str(e.get("reason", "evaluation did not pass"))
    return False, f"no evaluation for interval {interval_min}m horizon {horizon_steps}"

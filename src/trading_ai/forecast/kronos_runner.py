"""Thin wrapper around the vendored Kronos code (https://github.com/shiyu-coder/Kronos, MIT).

torch, pandas and the vendored `model` package are imported lazily, so this module can be imported
in the main virtualenv (no torch) and `available()` simply reports why the runner cannot run.

Kronos's own `sample_count > 1` averages the sampled paths inside the model call, which would hide
the spread. To get a distribution we instead submit N copies of the same series with
`sample_count=1`; each copy is an independent autoregressive sample.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np

from trading_ai.forecast.candles import Validated

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REPO_PATH = REPO_ROOT / "vendor" / "kronos"
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REQUIRED_MODULES = ("torch", "pandas", "einops", "huggingface_hub", "safetensors", "tqdm")


def kronos_repo_path() -> Path:
    return Path(os.environ.get("KRONOS_REPO_PATH") or DEFAULT_REPO_PATH)


def _git_head(repo: Path) -> str | None:
    head = repo / ".git" / "HEAD"
    try:
        ref = head.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if ref.startswith("ref: "):
        try:
            return (repo / ".git" / ref[5:]).read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return ref


def range_method_text(samples: int, T: float, top_p: float) -> str:
    return (
        f"10th-90th percentile (linear interpolation) of {samples} independently sampled Kronos "
        f"close paths, T={T:g}, top_p={top_p:g}; not a confidence interval"
    )


class KronosRunner:
    def __init__(
        self,
        model_id: str,
        model_revision: str,
        tokenizer_id: str,
        tokenizer_revision: str,
        code_revision: str,
        max_context: int,
        device: str | None = None,
        max_batch: int = 64,
    ) -> None:
        self.model_id = model_id
        self.model_revision = model_revision
        self.tokenizer_id = tokenizer_id
        self.tokenizer_revision = tokenizer_revision
        self.code_revision = code_revision
        self.max_context = int(max_context)
        self.device = device
        self.max_batch = max(1, int(max_batch))
        self._predictor: Any = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ availability
    def available(self) -> tuple[bool, str]:
        """Whether the runner can run here. Never raises."""
        try:
            for name, rev in (
                ("model_revision", self.model_revision),
                ("tokenizer_revision", self.tokenizer_revision),
                ("code_revision", self.code_revision),
            ):
                if not _SHA.match(rev or ""):
                    return False, f"{name} must be a pinned 40-character commit SHA"
            repo = kronos_repo_path()
            if not (repo / "model" / "kronos.py").is_file():
                return False, f"Kronos code not found at {repo} (set KRONOS_REPO_PATH)"
            head = _git_head(repo)
            if head is not None and head != self.code_revision:
                return False, f"Kronos checkout is at {head[:12]}, expected {self.code_revision[:12]}"
            missing = [m for m in _REQUIRED_MODULES if importlib.util.find_spec(m) is None]
            if missing:
                return False, "missing Python packages: " + ", ".join(missing)
            return True, "ok" if head else "ok (code revision not verifiable: no .git in checkout)"
        except Exception as exc:  # pragma: no cover - defensive
            return False, f"availability check failed: {type(exc).__name__}"

    # ------------------------------------------------------------------ loading
    def _load(self) -> Any:
        with self._lock:
            if self._predictor is not None:
                return self._predictor
            repo = str(kronos_repo_path())
            if repo not in sys.path:
                sys.path.insert(0, repo)
            import torch
            from model import (
                Kronos,
                KronosPredictor,
                KronosTokenizer,
            )

            tok = KronosTokenizer.from_pretrained(self.tokenizer_id, revision=self.tokenizer_revision)
            mdl = Kronos.from_pretrained(self.model_id, revision=self.model_revision)
            tok.eval()
            mdl.eval()
            torch.set_grad_enabled(False)
            self._predictor = KronosPredictor(
                mdl, tok, device=self.device, max_context=self.max_context
            )
            return self._predictor

    @property
    def resolved_device(self) -> str | None:
        return None if self._predictor is None else str(self._predictor.device)

    # ------------------------------------------------------------------ inference
    def sample_closes(
        self,
        contexts: list[Validated],
        horizon_steps: int,
        samples: int = 8,
        T: float = 1.0,
        top_p: float = 0.9,
        seed: int = 0,
    ) -> np.ndarray:
        """Independent sampled CLOSE paths, shape (len(contexts), samples, horizon_steps).

        All contexts must have the same length (Kronos batch requirement).
        """
        import pandas as pd
        import torch

        if not contexts:
            return np.zeros((0, samples, horizon_steps))
        if len({len(c) for c in contexts}) != 1:
            raise ValueError("all contexts must have the same length")
        pred = self._load()
        step = contexts[0].interval_min * 60.0
        dfs: list[Any] = []
        xts: list[Any] = []
        yts: list[Any] = []
        for c in contexts:
            df = pd.DataFrame(
                {"open": c.open, "high": c.high, "low": c.low, "close": c.close,
                 "volume": c.volume, "amount": c.amount}
            )
            x_ts = pd.Series(pd.to_datetime(c.ts, unit="s", utc=True))
            y_open = c.ts[-1] + step * np.arange(1, horizon_steps + 1)
            y_ts = pd.Series(pd.to_datetime(y_open, unit="s", utc=True))
            for _ in range(samples):
                dfs.append(df)
                xts.append(x_ts)
                yts.append(y_ts)
        torch.manual_seed(int(seed))
        out = np.empty((len(dfs), horizon_steps))
        for i in range(0, len(dfs), self.max_batch):
            res = pred.predict_batch(
                dfs[i:i + self.max_batch], xts[i:i + self.max_batch], yts[i:i + self.max_batch],
                pred_len=horizon_steps, T=T, top_p=top_p, sample_count=1, verbose=False,
            )
            for j, r in enumerate(res):
                out[i + j] = r["close"].to_numpy(dtype=float)
        return out.reshape(len(contexts), samples, horizon_steps)

    def predict(
        self,
        v: Validated,
        horizon_steps: int,
        samples: int = 8,
        T: float = 1.0,
        top_p: float = 0.9,
        seed: int = 0,
    ) -> dict[str, Any]:
        ctx = v.tail(self.max_context)
        paths = self.sample_closes([ctx], horizon_steps, samples, T, top_p, seed)[0]
        if not np.all(np.isfinite(paths)):
            raise ValueError("Kronos produced non-finite values")
        mean = paths.mean(axis=0)
        p10 = np.percentile(paths, 10, axis=0)
        p90 = np.percentile(paths, 90, axis=0)
        median = np.median(paths, axis=0)
        step = v.interval_min * 60.0
        path = [
            [float(v.cutoff_ts + (k + 1) * step), float(mean[k]), float(p10[k]), float(p90[k])]
            for k in range(horizon_steps)
        ]
        return {
            "path": path,
            "last_close": float(v.close[-1]),
            "range_method": range_method_text(samples, T, top_p),
            "context_len": len(ctx),
            "sample_count": samples,
            "params": {
                "T": T, "top_p": top_p, "top_k": 0, "seed": int(seed), "samples": samples,
                "max_context": self.max_context, "device": self.resolved_device,
                "amount": "close*volume", "median_close": [float(x) for x in median],
                "path_columns": ["ts_close", "mean_close", "p10_close", "p90_close"],
            },
        }

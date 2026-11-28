"""Strategy interface. Strategies are pure functions of past candles -> target weights in [0, 1]."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

import numpy as np


@dataclass(frozen=True)
class Candles:
    ts: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray

    def __len__(self) -> int:
        return len(self.ts)

    @classmethod
    def from_rows(cls, rows: list[Any]) -> Candles:
        def col(name: str) -> np.ndarray:
            return np.array([float(getattr(r, name)) for r in rows], dtype=float)

        return cls(col("ts"), col("open"), col("high"), col("low"), col("close"), col("volume"))

    def slice(self, end: int) -> Candles:
        return Candles(
            self.ts[:end],
            self.open[:end],
            self.high[:end],
            self.low[:end],
            self.close[:end],
            self.volume[:end],
        )


@dataclass(frozen=True)
class ParamSpec:
    name: str
    kind: Literal["int", "float"]
    low: float
    high: float
    default: float
    description: str = ""


class Strategy(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    param_specs: ClassVar[tuple[ParamSpec, ...]]

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params = self.validate_params(params or {})

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> dict[str, Any]:
        specs = {p.name: p for p in cls.param_specs}
        unknown = set(params) - set(specs)
        if unknown:
            raise ValueError(f"unknown params for {cls.name}: {sorted(unknown)}")
        out: dict[str, Any] = {}
        for name, spec in specs.items():
            v = params.get(name, spec.default)
            try:
                v = int(round(float(v))) if spec.kind == "int" else float(v)
            except (TypeError, ValueError) as e:
                raise ValueError(f"param {name} must be numeric") from e
            if not (spec.low <= v <= spec.high):
                raise ValueError(f"param {name}={v} outside [{spec.low}, {spec.high}]")
            out[name] = v
        cls.check_constraints(out)
        return out

    @classmethod
    def check_constraints(cls, params: dict[str, Any]) -> None:
        return None

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return cls.validate_params({})

    @property
    @abstractmethod
    def warmup_bars(self) -> int: ...

    @abstractmethod
    def _weights(self, c: Candles, bars_per_year: float) -> np.ndarray: ...

    def target_weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        """Target weight for each bar, using only information up to and including that bar."""
        if len(c) == 0:
            return np.zeros(0)
        w = np.asarray(self._weights(c, bars_per_year), dtype=float)
        w = np.nan_to_num(w, nan=0.0, posinf=0.0, neginf=0.0)
        w = np.clip(w, 0.0, 1.0)
        w[: min(self.warmup_bars, len(w))] = 0.0
        return w


STRATEGIES: dict[str, type[Strategy]] = {}


def register(cls: type[Strategy]) -> type[Strategy]:
    STRATEGIES[cls.name] = cls
    return cls


def build_strategy(name: str, params: dict[str, Any] | None = None) -> Strategy:
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}")
    return STRATEGIES[name](params)


def params_hash(name: str, params: dict[str, Any]) -> str:
    blob = json.dumps({"strategy": name, "params": params}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()

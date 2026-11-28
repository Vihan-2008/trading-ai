"""The owner's fund settings per market. No saved row means automatic."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FundConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # auto: the split follows each sleeve's risk-adjusted results; custom: the owner's split; off: no moves.
    mode: Literal["auto", "custom", "off"] = "auto"
    custom_trading_weight: float | None = Field(None, ge=0.0, le=1.0)
    brake: Literal["auto", "off"] = "auto"
    min_w: float = Field(0.10, ge=0.0, le=1.0)
    max_w: float = Field(0.60, ge=0.0, le=1.0)
    max_tilt: float = Field(0.10, ge=0.0, le=0.5)
    k: float = Field(0.05, ge=0.0, le=0.5)
    drift_band: float = Field(0.03, ge=0.0, le=0.5)
    max_shift_pct: float = Field(0.02, ge=0.0, le=0.2)
    min_shift_pct: float = Field(0.005, ge=0.0, le=0.2)
    trading_cash_floor_pct: float = Field(0.20, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check(self) -> FundConfigModel:
        if self.min_w > self.max_w:
            raise ValueError("min_w must not exceed max_w")
        if self.mode == "custom" and self.custom_trading_weight is None:
            raise ValueError("custom mode needs custom_trading_weight")
        if self.min_shift_pct > self.max_shift_pct:
            raise ValueError("min_shift_pct must not exceed max_shift_pct")
        return self


def fund_config_hash(cfg: FundConfigModel) -> str:
    return hashlib.sha256(json.dumps(cfg.model_dump(), sort_keys=True).encode()).hexdigest()

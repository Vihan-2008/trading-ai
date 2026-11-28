"""User-editable configuration for each book, versioned in `mode_configs`."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

Cadence = Literal["none", "daily", "weekly", "biweekly", "monthly"]


class _C(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class AssetTarget(_C):
    symbol: Annotated[str, Field(min_length=3, max_length=48)]
    weight: float = Field(gt=0, le=1)  # share of the invested (non-reserve) portion


class Schedule(_C):
    cadence: Cadence = "monthly"
    weekday: int = Field(0, ge=0, le=6)  # weekly/biweekly: 0 = Monday
    day_of_month: int = Field(1, ge=1, le=28)
    hour: int = Field(11, ge=0, le=23)  # market-local hour (crypto: UTC)


class Contribution(_C):
    amount: float = Field(0, ge=0, le=1e12)  # book currency, added as new paper capital (not profit)
    schedule: Schedule = Schedule(cadence="none")


class Rebalance(_C):
    method: Literal["none", "threshold", "calendar", "both"] = "threshold"
    drift_threshold: float = Field(0.05, gt=0, le=0.5)  # absolute weight difference
    calendar: Literal["monthly", "quarterly"] = "quarterly"
    allow_sells: bool = True  # False = rebalance only by directing new cash to underweights
    min_trade: float = Field(25, ge=0)


class AutoPick(_C):
    """How the app picks assets/symbols itself when the book is in automatic mode."""

    count: int | None = Field(None, ge=1, le=20)  # None = the market's default (see modes.auto)
    refresh: Literal["monthly", "quarterly"] = "monthly"


class InvestingConfig(_C):
    kind: Literal["investing"] = "investing"
    # auto = the app picks the assets and target weights from market data and refreshes them;
    # custom = the list below is yours. Old configs without the field stay "custom".
    allocation: Literal["auto", "custom"] = "custom"
    auto: AutoPick = AutoPick()
    assets: list[AssetTarget] = Field(default_factory=list, max_length=30)
    # Assets the automatic selection dropped: sold by rebalancing (target 0), then removed from here.
    phase_out: list[Annotated[str, Field(min_length=3, max_length=48)]] = Field(default_factory=list, max_length=30)
    cash_reserve_pct: float = Field(0.05, ge=0, le=0.9)
    contribution: Contribution = Contribution()
    purchase: Schedule = Schedule(cadence="weekly", weekday=0, hour=11)
    rebalance: Rebalance = Rebalance()
    max_order_notional: float = Field(1000, gt=0)  # used only when limits_mode == "custom"
    # auto = order sizes and minimum trade scale with this book's value; custom = the numbers you enter
    limits_mode: Literal["auto", "custom"] = "auto"
    ai_review: Literal["advisory", "off"] = "advisory"  # AI may defer or shrink, never increase
    # Deploy the initial capital on the first scan instead of waiting for the first scheduled date.
    start_immediately: bool = True
    # "Satellite": up to this share of the book may hold researched opportunities OUTSIDE the target list
    # (e.g. names politicians or major funds bought). Rebalancing never sells satellite positions; each has
    # its own stop and time limit. 0 disables it.
    satellite_pct: float = Field(0.10, ge=0, le=0.5)
    satellite_stop_pct: float = Field(0.15, gt=0, lt=1)
    satellite_max_hold_days: int = Field(180, ge=7, le=3650)

    @model_validator(mode="after")
    def _weights(self) -> InvestingConfig:
        if not self.assets:
            if self.allocation == "custom":
                raise ValueError("add at least one asset (or choose automatic selection)")
            return self  # automatic: assets are filled in once market data is available
        total = sum(a.weight for a in self.assets)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"target weights must sum to 1.0 (they sum to {total:.4f})")
        syms = [a.symbol for a in self.assets]
        if len(set(syms)) != len(syms):
            raise ValueError("each asset may appear once")
        if set(syms) & set(self.phase_out):
            raise ValueError("an asset cannot be both a target and phased out")
        return self


class Exits(_C):
    stop_atr_mult: float = Field(2.0, gt=0.2, le=10)
    target_r: float = Field(2.0, gt=0.2, le=10)  # target distance as a multiple of stop distance
    max_hold_hours: float = Field(48, gt=0, le=24 * 60)


class TradingConfig(_C):
    kind: Literal["trading"] = "trading"
    timeframe: Literal["15m", "1h", "4h", "1d"] = "1h"
    # auto = the app picks the most liquid eligible symbols and refreshes them; custom = your list.
    symbols_mode: Literal["auto", "custom"] = "custom"
    auto: AutoPick = AutoPick()
    symbols: list[str] = Field(default_factory=list, max_length=40)
    setups: list[Literal["trend_pullback", "range_mean_reversion", "volume_breakout"]] = [
        "trend_pullback", "range_mean_reversion", "volume_breakout"
    ]
    risk_per_trade_pct: float = Field(0.005, gt=0, le=0.05)  # equity lost if the stop is hit
    max_position_pct: float = Field(0.2, gt=0, le=1)
    max_exposure_pct: float = Field(0.5, gt=0, le=1)
    max_open_positions: int = Field(3, ge=1, le=20)
    max_daily_loss_pct: float = Field(0.02, gt=0, lt=1)
    max_order_notional: float = Field(1000, gt=0)  # used only when limits_mode == "custom"
    limits_mode: Literal["auto", "custom"] = "auto"
    exits: Exits = Exits()
    use_forecast: Literal["auto", "off"] = "auto"  # auto = only where the evaluation justifies it
    # auto = paper short selling in downtrends wherever the market's hard limits switch it on; off = long only
    short_selling: Literal["auto", "off"] = "auto"
    # Skip a setup (before any model call) unless the target move is at least this multiple of the
    # round-trip cost (fees + slippage). Chosen on replay evidence: see docs/STRATEGY_EVAL.md.
    min_reward_cost_ratio: float = Field(3.0, ge=0, le=20)

    @model_validator(mode="after")
    def _consistent(self) -> TradingConfig:
        if self.max_position_pct > self.max_exposure_pct:
            raise ValueError("max_position_pct cannot exceed max_exposure_pct")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("each symbol may appear once")
        if not self.symbols and self.symbols_mode == "custom":
            raise ValueError("add at least one symbol (or choose automatic selection)")
        return self

    @model_serializer(mode="wrap")
    def _rollback_safe(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Images from before short selling forbid unknown keys: leave the default out of stored configs so they
        # still load after a rollback (and keep their hash). Only an explicit "off" is written.
        d: dict[str, Any] = handler(self)
        if d.get("short_selling") == "auto":
            d.pop("short_selling")
        return d


ModeConfigModel = InvestingConfig | TradingConfig

TIMEFRAME_MIN = {"15m": 15, "1h": 60, "4h": 240, "1d": 1440}


def parse_config(data: dict[str, Any]) -> ModeConfigModel:
    if data.get("kind") == "trading":
        return TradingConfig.model_validate(data)
    return InvestingConfig.model_validate(data)


def config_hash(cfg: ModeConfigModel) -> str:
    return hashlib.sha256(json.dumps(cfg.model_dump(), sort_keys=True).encode()).hexdigest()


def user_max_order(cfg: ModeConfigModel) -> float:
    """The user's own per-order cap: none in auto mode (hard relative limits apply)."""
    return cfg.max_order_notional if cfg.limits_mode == "custom" else float("inf")


def min_trade_for(cfg: InvestingConfig, equity: float, venue_min: float) -> float:
    """Smallest worthwhile trade: auto = 1% of the book (never below the venue minimum)."""
    if cfg.limits_mode == "custom":
        return max(cfg.rebalance.min_trade, venue_min)
    return max(venue_min, 0.01 * equity)


def short_limits(hard: dict[str, Any], market: str) -> dict[str, float] | None:
    """The market's paper short-selling limits from plain hard-limit data, or None where shorts are off."""
    s = ((hard or {}).get("shorts") or {}).get(market) or {}
    if not s.get("enabled"):
        return None
    return {k: float(v) for k, v in s.items() if k != "enabled"}


def order_bounds(hard: dict[str, Any], mode: str, market: str, equity: float) -> tuple[float, float]:
    """(min order, max order) from plain hard-limit data (see risk.limits.order_bounds_dict)."""
    ol = hard.get("order_limits") or {}
    fx = hard.get("fixed") or {}
    usd = market in ("crypto", "us")
    if ol.get("mode") == "relative":
        pct = ol["trading_max_order_pct"] if mode == "trading" else ol["investing_max_order_pct"]
        cap = ol.get("absolute_max_order_usd" if usd else "absolute_max_order_inr")
        mx = max(0.0, pct * equity)
        return float((ol.get("min_order") or {}).get(market, 0.0)), (min(mx, cap) if cap else mx)
    if mode == "trading":
        return float(fx.get("min_usd", 20.0)), float(fx.get("trading_max_usd", 1500.0))
    if usd:
        return float(fx.get("min_usd", 20.0)), float(fx.get("investing_max_usd", 5000.0))
    return float(fx.get("min_inr", 1000.0)), float(fx.get("investing_max_inr", 400000.0))


def check_ceilings(cfg: ModeConfigModel, ceilings: dict[str, float]) -> list[str]:
    """User settings may tighten the hard limits, never loosen them. Returns violations."""
    errs: list[str] = []
    if isinstance(cfg, TradingConfig):
        pairs = {
            "max_position_pct": cfg.max_position_pct,
            "max_exposure_pct": cfg.max_exposure_pct,
            "max_daily_loss_pct": cfg.max_daily_loss_pct,
        }
    else:
        pairs = {"max_asset_weight": max((a.weight for a in cfg.assets), default=0.0) * (1 - cfg.cash_reserve_pct)}
    if cfg.limits_mode == "custom":
        pairs["max_order_notional"] = cfg.max_order_notional
    for k, v in pairs.items():
        cap = ceilings.get(k)
        if cap is not None and v > cap + 1e-12:
            errs.append(f"{k} {v:g} exceeds the hard limit {cap:g} (config/risk_limits.yaml)")
    return errs

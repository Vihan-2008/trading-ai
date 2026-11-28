"""Hard risk limits: loaded from a read-only YAML file, immutable in memory."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ShortLimits(BaseModel):
    """Paper short selling on one market's trading books. Hard limits: file only. Off unless switched on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    max_short_exposure_pct: float = Field(0.25, gt=0, le=1)  # all shorts of a book, of its equity
    max_short_position_pct: float = Field(0.10, gt=0, le=1)  # one symbol held short, of the book's equity
    borrow_bps_per_year: float = Field(0.0, ge=0, le=100_000)  # cost of borrowing what is held short
    open_fee_bps: float = Field(0.0, ge=0, le=1000)  # charged once on the amount sold short

    @model_validator(mode="after")
    def _caps(self) -> ShortLimits:
        if self.max_short_position_pct > self.max_short_exposure_pct:
            raise ValueError("max_short_position_pct cannot exceed max_short_exposure_pct")
        return self


class MarketLimits(BaseModel):
    """Which instruments of one market are eligible, by liquidity floors. Hard limits: file only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    all_liquid: bool = False  # every instrument passing the floors below (else allowed_symbols only)
    min_daily_value: float = Field(0, ge=0)  # 24h / average daily traded value, market currency
    max_spread_pct: float = Field(0.005, gt=0, lt=1)  # used where a spread is observable
    min_price: float = Field(0, ge=0)  # stocks: avoid penny shares
    # Trading on this market needs an intraday price feed; EOD-only markets are investing-only.
    trading_allowed: bool = True
    short: ShortLimits = Field(default_factory=ShortLimits)
    # Paper shorts ONLY for gate-confirmed Strategy Lab pair findings in the market's lab book (lab:<market>).
    # Kept apart from `short` so nothing that reads `short` (the desk, its trading book, the settings forms) can
    # see shorts switched on, and so an image older than Lab pairs refuses this file instead of shorting.
    lab_short: ShortLimits = Field(default_factory=ShortLimits)

    @model_validator(mode="after")
    def _short_needs_trading(self) -> MarketLimits:
        if (self.short.enabled or self.lab_short.enabled) and not self.trading_allowed:
            raise ValueError("short selling needs trading_allowed on the market")
        return self


class InvestingLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_order_notional_usd: float = Field(5000, gt=0)
    max_order_notional_inr: float = Field(400000, gt=0)
    max_asset_weight: float = Field(0.6, gt=0, le=1)  # of the investing book's equity
    max_orders_per_day: int = Field(40, gt=0)
    min_order_notional_inr: float = Field(1000, ge=0)


class OrderLimits(BaseModel):
    """Order-size hard limits. `relative` scales with each book's equity (small and large accounts both
    work); `fixed` keeps the v1 dollar values from risk_limits.yaml / the investing section."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["relative", "fixed"] = "fixed"
    # Venue minimums, in the market's currency: Kraken costmin 0.5 USD (AssetPairs, checked 2026-11-13);
    # US fractional shares 1 USD; NSE trades whole shares (lot size is enforced separately), so 0.
    min_order: dict[str, float] = Field(default_factory=lambda: {"crypto": 0.5, "us": 1.0, "in": 0.0})
    trading_max_order_pct: float = Field(0.25, gt=0, le=1)  # of the book's equity, per order
    investing_max_order_pct: float = Field(0.5, gt=0, le=1)
    absolute_max_order_usd: float | None = Field(None, gt=0)  # optional extra cap for large accounts
    absolute_max_order_inr: float | None = Field(None, gt=0)


class RiskLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_symbols: tuple[str, ...]
    max_position_pct: float = Field(gt=0, le=1)
    max_gross_exposure_pct: float = Field(gt=0, le=1)  # <= 1 means no leverage
    max_order_notional: float = Field(gt=0)
    min_order_notional: float = Field(ge=0)
    max_orders_per_hour: int = Field(gt=0)
    max_daily_loss_pct: float = Field(gt=0, lt=1)
    max_drawdown_pct: float = Field(gt=0, lt=1)
    max_price_deviation_pct: float = Field(gt=0, lt=1)
    max_data_age_seconds: int = Field(gt=0)
    max_spread_pct: float = Field(gt=0, lt=1)
    # Protective full exits, measured against each position's average cost (fees included).
    stop_loss_pct: float = Field(gt=0, lt=1)
    take_profit_pct: float = Field(gt=0, lt=10)
    # The v1 single-account engine is long-only and unleveraged; these stay false. Paper short selling on
    # v2 trading books is switched per market in market_limits.yaml (`short:`), and gross exposure there
    # (longs plus shorts) stays within max_gross_exposure_pct of equity: still no leverage.
    allow_short: Literal[False] = False
    allow_leverage: Literal[False] = False
    # v2: markets beyond the explicit allowlist, and investing-mode ceilings.
    markets: dict[Literal["crypto", "us", "in"], MarketLimits] = Field(default_factory=dict)
    investing: InvestingLimits = Field(default_factory=InvestingLimits)
    order_limits: OrderLimits = Field(default_factory=OrderLimits)
    # The trading limits above are in USD; they apply to USD trading books only.

    def min_order(self, market: str) -> float:
        ol = self.order_limits
        if ol.mode == "relative":
            return float(ol.min_order.get(market, 0.0))
        return self.min_order_notional if market in ("crypto", "us") else self.investing.min_order_notional_inr

    def max_order(self, mode: str, market: str, equity: float) -> float:
        """Largest single order for a book of this size (relative) or the fixed v1 value."""
        ol = self.order_limits
        usd = market in ("crypto", "us")
        if ol.mode == "relative":
            pct = ol.trading_max_order_pct if mode == "trading" else ol.investing_max_order_pct
            cap = ol.absolute_max_order_usd if usd else ol.absolute_max_order_inr
            v = max(0.0, pct * equity)
            return min(v, cap) if cap else v
        if mode == "trading":
            return self.max_order_notional
        return self.investing.max_order_notional_usd if usd else self.investing.max_order_notional_inr

    def market(self, market: str) -> MarketLimits:
        return self.markets.get(market, MarketLimits())  # type: ignore[call-overload]

    def is_eligible(self, symbol: str, market: str, liquidity: dict[str, float] | None) -> tuple[
        bool, str
    ]:
        """Hard eligibility: explicit allowlist, or an enabled market's liquidity floors."""
        if symbol in self.allowed_symbols:
            return True, "in allowed_symbols"
        m = self.market(market)
        if not m.enabled:
            return False, f"market {market} not enabled in risk limits"
        if not m.all_liquid:
            return False, f"{symbol} not in allowed_symbols"
        liq = liquidity or {}
        value = float(liq.get("daily_value", 0.0) or 0.0)
        if value < m.min_daily_value:
            return False, f"daily traded value {value:,.0f} below floor {m.min_daily_value:,.0f}"
        price = float(liq.get("price", 0.0) or 0.0)
        if price < m.min_price:
            return False, f"price {price:g} below floor {m.min_price:g}"
        spread = liq.get("spread_pct")
        if spread is not None and float(spread) > m.max_spread_pct:
            return False, f"spread {float(spread):.3%} above {m.max_spread_pct:.3%}"
        return True, "passes market liquidity floors"

    @model_validator(mode="after")
    def _consistent(self) -> RiskLimits:
        if self.max_position_pct > self.max_gross_exposure_pct:
            raise ValueError("max_position_pct cannot exceed max_gross_exposure_pct")
        if self.min_order_notional >= self.max_order_notional:
            raise ValueError("min_order_notional must be below max_order_notional")
        return self


MARKET_LIMITS_FILE = "market_limits.yaml"


def load_limits(path: Path, market_path: Path | None = None) -> tuple[RiskLimits, str]:
    """Return (limits, digest). Never writes either file.

    `market_path` (default: market_limits.yaml next to `path`) holds the v2 `markets:` and
    `investing:` sections. Without it the digest is the sha256 of risk_limits.yaml alone (unchanged
    from v1); with it, the digest is sha256 over both files' hashes."""
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    data = yaml.safe_load(raw.decode("utf-8")) or {}
    mp = Path(market_path) if market_path is not None else Path(path).with_name(MARKET_LIMITS_FILE)
    if mp.exists():
        mraw = mp.read_bytes()
        extra = yaml.safe_load(mraw.decode("utf-8")) or {}
        unknown = set(extra) - {"markets", "investing", "order_limits"}
        if unknown:
            raise ValueError(f"{mp.name}: unknown sections {sorted(unknown)}")
        overlap = set(extra) & set(data)
        if overlap:
            raise ValueError(f"{sorted(overlap)} defined in both {Path(path).name} and {mp.name}")
        data.update(extra)
        digest = hashlib.sha256((digest + hashlib.sha256(mraw).hexdigest()).encode()).hexdigest()
    return RiskLimits.model_validate(data), digest


def ceilings_for(limits: RiskLimits, mode: str, market: str) -> dict[str, float]:
    """Hard ceilings a user's book settings must stay within (see modes.config.check_ceilings).
    With relative order limits there is no fixed order ceiling unless an absolute cap is set; the
    engine caps every order at pct x book equity when it is placed."""
    ol = limits.order_limits
    if ol.mode == "relative":
        cap = ol.absolute_max_order_usd if market in ("crypto", "us") else ol.absolute_max_order_inr
        order_cap: dict[str, float] = {"max_order_notional": cap} if cap else {}
    elif mode == "trading":
        order_cap = {"max_order_notional": limits.max_order_notional}
    else:
        il0 = limits.investing
        order_cap = {"max_order_notional": il0.max_order_notional_usd if market in ("crypto", "us")
                     else il0.max_order_notional_inr}
    if mode == "trading":
        return {
            "max_position_pct": limits.max_position_pct,
            "max_exposure_pct": limits.max_gross_exposure_pct,
            "max_daily_loss_pct": limits.max_daily_loss_pct,
            **order_cap,
        }
    return {"max_asset_weight": limits.investing.max_asset_weight, **order_cap}


def short_limits_dict(limits: RiskLimits) -> dict[str, dict[str, float | bool]]:
    """market -> short-selling limits, as plain data (for processes that must not import the risk package)."""
    return {m: limits.market(m).short.model_dump() for m in ("crypto", "us", "in")}


def lab_short_limits_dict(limits: RiskLimits) -> dict[str, dict[str, float | bool]]:
    """market -> paper-short limits of the Lab's pair findings (lab books only), as plain data."""
    return {m: limits.market(m).lab_short.model_dump() for m in ("crypto", "us", "in")}


def order_bounds_dict(limits: RiskLimits) -> dict[str, object]:
    """Plain-data description of order bounds for processes that must not import the risk package."""
    return {"order_limits": limits.order_limits.model_dump(), "shorts": short_limits_dict(limits),
            "lab_shorts": lab_short_limits_dict(limits), "fixed": {
        "min_usd": limits.min_order_notional, "min_inr": limits.investing.min_order_notional_inr,
        "trading_max_usd": limits.max_order_notional,
        "investing_max_usd": limits.investing.max_order_notional_usd,
        "investing_max_inr": limits.investing.max_order_notional_inr}}

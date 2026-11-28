"""Simulated cost models per market. Pure functions; rates come from config/fee_schedules.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field


class _F(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CryptoFees(_F):
    taker_bps: float = Field(80, ge=0)
    extra_slippage_bps: float = Field(2, ge=0)


class USFees(_F):
    commission_per_order: float = Field(0, ge=0)
    sec_fee_per_million_sell: float = Field(20.60, ge=0)
    finra_taf_per_share_sell: float = Field(0.000195, ge=0)
    finra_taf_max_per_trade: float = Field(9.79, ge=0)
    slippage_bps: float = Field(3, ge=0)
    assumed_half_spread_bps: float = Field(5, ge=0)


class INFees(_F):
    brokerage_pct: float = Field(0, ge=0)
    brokerage_max_per_order: float = Field(20, ge=0)
    stt_pct: float = Field(0.001, ge=0)
    stamp_duty_buy_pct: float = Field(0.00015, ge=0)
    exchange_txn_pct: float = Field(0.0000307, ge=0)
    sebi_fee_pct: float = Field(0.000001, ge=0)
    gst_pct: float = Field(0.18, ge=0)
    dp_charge_per_sell: float = Field(15.93, ge=0)
    slippage_bps: float = Field(5, ge=0)


class FeeSchedules(_F):
    crypto: CryptoFees = CryptoFees()
    us: USFees = USFees()
    in_: INFees = Field(INFees(), alias="in")


def load_fee_schedules(path: Path | None) -> FeeSchedules:
    if path is None or not Path(path).exists():
        return FeeSchedules()
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return FeeSchedules.model_validate(data)


def fees_for(market: str, side: str, qty: float, notional: float, sched: FeeSchedules,
             crypto_taker_bps: float | None = None) -> tuple[float, dict[str, Any]]:
    """Total fee in the market currency and an itemised breakdown."""
    if market == "crypto":
        bps = crypto_taker_bps if crypto_taker_bps is not None else sched.crypto.taker_bps
        fee = notional * bps / 1e4
        return fee, {"taker": round(fee, 8), "taker_bps": bps}
    if market == "us":
        f = sched.us
        items: dict[str, Any] = {"commission": f.commission_per_order}
        if side == "sell":
            items["sec_fee"] = round(notional * f.sec_fee_per_million_sell / 1e6, 6)
            items["finra_taf"] = round(min(qty * f.finra_taf_per_share_sell, f.finra_taf_max_per_trade), 6)
        return float(sum(v for v in items.values())), items
    f2 = sched.in_
    brokerage = min(notional * f2.brokerage_pct, f2.brokerage_max_per_order)
    txn = notional * f2.exchange_txn_pct
    sebi = notional * f2.sebi_fee_pct
    dp = f2.dp_charge_per_sell if side == "sell" else 0.0
    items = {
        "brokerage": brokerage,
        "stt": notional * f2.stt_pct,
        "stamp_duty": notional * f2.stamp_duty_buy_pct if side == "buy" else 0.0,
        "exchange_txn": txn,
        "sebi": sebi,
        "dp_charge": dp,
        "gst": (brokerage + txn + sebi + dp) * f2.gst_pct,
    }
    items = {k: round(v, 4) for k, v in items.items()}
    return float(sum(items.values())), items

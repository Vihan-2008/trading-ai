"""Deterministic trading arithmetic: entry sizing, stops, targets, open risk."""

from __future__ import annotations

from dataclasses import dataclass

from trading_ai.modes.config import TradingConfig


@dataclass(frozen=True)
class EntryPlan:
    ok: bool
    reason: str
    entry: float = 0.0
    stop: float = 0.0
    target: float = 0.0
    notional: float = 0.0
    risk_amount: float = 0.0
    max_hold_hours: float = 0.0
    binding: str = ""
    direction: str = "long"  # short: sell first, stop above, target below


def plan_entry(
    cfg: TradingConfig,
    *,
    equity: float,
    cash: float,
    price: float,
    atr: float,
    gross_exposure: float,  # current value of open positions in this book
    open_positions: int,
    max_order_hard: float,
    fee_rate: float,
    direction: str = "long",
    short: dict[str, float] | None = None,  # short limits of the market (plain data), needed for a short
    short_exposure: float = 0.0,  # value of everything this book already holds short
) -> EntryPlan:
    if price <= 0 or atr <= 0 or equity <= 0:
        return EntryPlan(False, "price, ATR and equity must be positive")
    if open_positions >= cfg.max_open_positions:
        return EntryPlan(False, f"already {open_positions} open positions (max {cfg.max_open_positions})")
    is_short = direction == "short"
    if is_short and not short:
        return EntryPlan(False, "short selling is not available on this market", direction=direction)
    dist = cfg.exits.stop_atr_mult * atr
    stop = price + dist if is_short else price - dist
    if stop <= 0:
        return EntryPlan(False, "stop would be at or below zero")
    target = price - cfg.exits.target_r * dist if is_short else price + cfg.exits.target_r * dist
    if target <= 0:
        return EntryPlan(False, "target would be at or below zero", direction=direction)
    reward_pct = abs(target - price) / price
    # a short also pays to open it and to borrow it for as long as it may be held
    extra = 0.0
    if is_short and short:
        extra = (float(short.get("open_fee_bps", 0.0)) / 1e4
                 + float(short.get("borrow_bps_per_year", 0.0)) / 1e4 * cfg.exits.max_hold_hours / 8760.0)
    cost = 2 * fee_rate + extra
    hurdle = cfg.min_reward_cost_ratio * cost
    if cfg.min_reward_cost_ratio > 0 and reward_pct < hurdle:
        return EntryPlan(False, f"target move {reward_pct:.2%} is below {cfg.min_reward_cost_ratio:g}x the "
                                f"round-trip cost ({cost:.2%}{' incl. borrowing' if extra else ''}): no edge after fees",
                         binding="cost_gate", direction=direction)
    risk_amt = equity * cfg.risk_per_trade_pct
    per_unit = dist + price * cost  # loss at the stop incl. round-trip fees (and borrowing)
    caps = {
        "risk_per_trade": risk_amt / per_unit * price,
        "max_position_pct": cfg.max_position_pct * equity,
        "max_exposure_pct": max(0.0, cfg.max_exposure_pct * equity - gross_exposure),
        "max_order_notional": min(cfg.max_order_notional if cfg.limits_mode == "custom" else float("inf"),
                                  max_order_hard),
        "cash": cash / (1 + fee_rate) * 0.995,
    }
    if is_short and short:
        caps["max_short_position_pct"] = float(short.get("max_short_position_pct", 0.0)) * equity
        caps["max_short_exposure_pct"] = max(0.0, float(short.get("max_short_exposure_pct", 0.0)) * equity
                                             - short_exposure)
    binding = min(caps, key=lambda k: caps[k])
    notional = max(0.0, caps[binding])
    if notional <= 0:
        return EntryPlan(False, f"no room: {binding}", binding=binding)
    return EntryPlan(
        True,
        f"size set by {binding}",
        entry=price,
        stop=stop,
        target=target,
        notional=notional,
        risk_amount=notional / price * per_unit,
        max_hold_hours=cfg.exits.max_hold_hours,
        binding=binding,
        direction=direction,
    )


def open_risk(qty: float, mark: float, stop: float | None) -> float:
    """Money lost if the stop fills at its trigger from the current mark (0 without a stop). Signed qty: for a
    short (qty < 0) the stop is above the mark and the same formula gives the loss."""
    if stop is None or qty == 0:
        return 0.0
    return max(0.0, qty * (mark - stop))

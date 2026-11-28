"""Pure, deterministic pre-trade risk checks. No I/O, no AI, no randomness."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from trading_ai.risk.limits import RiskLimits

Outcome = Literal["approved", "resized", "rejected", "noop"]
CASH_BUFFER = 0.995  # leave room for fees + slippage on buys


@dataclass(frozen=True)
class MarketView:
    symbol: str
    bid: float
    ask: float
    last_close: float
    age_seconds: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_pct(self) -> float:
        return (self.ask - self.bid) / self.mid if self.mid > 0 else math.inf


@dataclass(frozen=True)
class PortfolioView:
    cash: float
    positions: dict[str, float]  # symbol -> qty
    prices: dict[str, float]  # symbol -> mark price
    peak_equity: float
    day_start_equity: float
    orders_last_hour: int
    kill_switch: bool = False
    trading_paused: bool = False
    avg_prices: dict[str, float] = field(default_factory=dict)  # symbol -> average cost basis

    @property
    def equity(self) -> float:
        return self.cash + sum(q * self.prices.get(s, 0.0) for s, q in self.positions.items())

    def weight(self, symbol: str) -> float:
        eq = self.equity
        if eq <= 0:
            return 0.0
        return self.positions.get(symbol, 0.0) * self.prices.get(symbol, 0.0) / eq

    @property
    def drawdown(self) -> float:
        return max(0.0, 1 - self.equity / self.peak_equity) if self.peak_equity > 0 else 0.0

    @property
    def daily_loss(self) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return max(0.0, 1 - self.equity / self.day_start_equity)


@dataclass(frozen=True)
class Intent:
    symbol: str
    target_weight: float


@dataclass
class RiskDecision:
    outcome: Outcome
    requested_weight: float
    approved_weight: float
    side: Literal["buy", "sell"] | None = None
    quantity: float = 0.0
    notional: float = 0.0
    reasons: list[str] = field(default_factory=list)
    halt: str | None = None  # set when this evaluation must trigger the kill switch


@dataclass(frozen=True)
class ProtectiveExit:
    symbol: str
    reason: Literal["stop_loss", "take_profit"]
    price: float
    avg_price: float


def protective_exits(pf: PortfolioView, limits: RiskLimits) -> list[ProtectiveExit]:
    """Positions that have crossed the stop-loss or take-profit level versus average cost."""
    out: list[ProtectiveExit] = []
    for sym, qty in pf.positions.items():
        avg = pf.avg_prices.get(sym, 0.0)
        px = pf.prices.get(sym, 0.0)
        if qty <= 0 or avg <= 0 or px <= 0:
            continue
        ret = px / avg - 1
        if ret <= -limits.stop_loss_pct:
            out.append(ProtectiveExit(sym, "stop_loss", px, avg))
        elif ret >= limits.take_profit_pct:
            out.append(ProtectiveExit(sym, "take_profit", px, avg))
    return out


class RiskEngine:
    def __init__(self, limits: RiskLimits) -> None:
        self.limits = limits

    def portfolio_halt_reason(self, pf: PortfolioView) -> str | None:
        if pf.drawdown >= self.limits.max_drawdown_pct:
            return (
                f"max_drawdown breached ({pf.drawdown:.2%} >= {self.limits.max_drawdown_pct:.2%})"
            )
        return None

    def evaluate(
        self, intent: Intent, pf: PortfolioView, market: MarketView | None
    ) -> RiskDecision:
        L = self.limits
        req = intent.target_weight
        reasons: list[str] = []

        def reject(msg: str, halt: str | None = None) -> RiskDecision:
            return RiskDecision("rejected", req, pf.weight(intent.symbol), reasons=[msg], halt=halt)

        if not isinstance(req, (int, float)) or not math.isfinite(req):
            return reject("target weight is not a finite number")
        if intent.symbol not in L.allowed_symbols:
            return reject(f"symbol {intent.symbol} not in allowlist")
        if market is None:
            return reject("no market data")
        if market.age_seconds > L.max_data_age_seconds:
            return reject(f"stale market data ({market.age_seconds:.0f}s old)")
        if market.bid <= 0 or market.ask <= 0 or market.ask < market.bid:
            return reject("invalid quote")
        if market.spread_pct > L.max_spread_pct:
            return reject(f"spread too wide ({market.spread_pct:.3%})")
        if (
            market.last_close > 0
            and abs(market.mid / market.last_close - 1) > L.max_price_deviation_pct
        ):
            return reject("price sanity check failed (quote far from last close)")

        equity = pf.equity
        if equity <= 0:
            return reject("non-positive equity")

        target = float(req)
        if target < 0:
            target = 0.0
            reasons.append("short selling not allowed: target clamped to 0")

        cur_qty = pf.positions.get(intent.symbol, 0.0)
        cur_w = pf.weight(intent.symbol)

        halt = self.portfolio_halt_reason(pf)
        blocked: list[str] = []
        if pf.kill_switch:
            blocked.append("kill switch active")
        if halt:
            blocked.append(halt)
        if pf.trading_paused:
            blocked.append("trading paused by supervisor")
        if pf.daily_loss >= L.max_daily_loss_pct:
            blocked.append(f"daily loss limit reached ({pf.daily_loss:.2%})")

        if target > L.max_position_pct:
            reasons.append(f"capped to max_position_pct {L.max_position_pct:.0%}")
            target = L.max_position_pct

        other_gross = (
            sum(q * pf.prices.get(s, 0.0) for s, q in pf.positions.items() if s != intent.symbol)
            / equity
        )
        if other_gross + target > L.max_gross_exposure_pct:
            target = max(0.0, L.max_gross_exposure_pct - other_gross)
            reasons.append(f"capped by max_gross_exposure_pct {L.max_gross_exposure_pct:.0%}")

        if blocked and target > cur_w:
            target = cur_w
            reasons.append("reduce-only: " + "; ".join(blocked))

        delta_notional = (target - cur_w) * equity
        if delta_notional > 0:
            max_buy = max(0.0, pf.cash * CASH_BUFFER)
            if delta_notional > max_buy:
                delta_notional = max_buy
                reasons.append("capped by available cash")
        # Order-size cap applies to risk-increasing orders only; exits are never throttled.
        if delta_notional > L.max_order_notional:
            delta_notional = L.max_order_notional
            reasons.append(f"capped to max_order_notional {L.max_order_notional:.0f}")

        full_exit = target == 0.0 and cur_qty > 0
        if abs(delta_notional) < L.min_order_notional and not (full_exit and delta_notional < 0):
            msg = "change below min_order_notional"
            return RiskDecision("noop", req, cur_w, reasons=reasons + [msg] + blocked, halt=halt)

        reducing = delta_notional < 0
        if pf.orders_last_hour >= L.max_orders_per_hour and not reducing:
            return reject("max_orders_per_hour reached", halt=halt)

        if delta_notional > 0:
            side: Literal["buy", "sell"] = "buy"
            qty = delta_notional / market.ask
        else:
            side = "sell"
            qty = min(cur_qty, -delta_notional / market.bid)
            if full_exit:
                qty = cur_qty
        if qty <= 0:
            return RiskDecision("noop", req, cur_w, reasons=reasons + ["zero quantity"], halt=halt)

        price = market.ask if side == "buy" else market.bid
        notional = qty * price
        new_w = cur_w + (notional if side == "buy" else -notional) / equity
        outcome: Outcome = "resized" if reasons else "approved"
        return RiskDecision(
            outcome,
            req,
            max(0.0, new_w),
            side=side,
            quantity=qty,
            notional=notional,
            reasons=reasons or ["within limits"],
            halt=halt,
        )

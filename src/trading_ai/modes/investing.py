"""Deterministic investing plans: deploy cash toward targets, and check whether to rebalance.

Weights here are shares of the book's *equity* (cash + holdings). A target weight w for an asset in
the config is a share of the invested part, so its equity target is w * (1 - cash_reserve_pct).
Holding through volatility is the default: nothing here sells because a price fell.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from trading_ai.modes.config import InvestingConfig


@dataclass
class Leg:
    symbol: str
    side: str  # buy|sell
    notional: float
    reason: str


@dataclass
class Plan:
    kind: str  # scheduled_purchase | rebalance | hold
    legs: list[Leg] = field(default_factory=list)
    explanation: list[str] = field(default_factory=list)
    drift: dict[str, dict[str, float]] = field(default_factory=dict)
    # the money behind a purchase: equity, cash, the reserve kept back, what could be spent and how it was split
    budget: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out = {
            "kind": self.kind,
            "legs": [asdict(leg) for leg in self.legs],
            "explanation": self.explanation,
            "drift": self.drift,
        }
        if self.budget:
            out["budget"] = self.budget
        return out


def targets(cfg: InvestingConfig) -> dict[str, float]:
    inv = 1.0 - cfg.cash_reserve_pct
    return {a.symbol: a.weight * inv for a in cfg.assets}


def core_values(cfg: InvestingConfig, values: dict[str, float]) -> dict[str, float]:
    """Holdings in the target list, plus assets being phased out (target 0) after the automatic
    selection dropped them. Other holdings are the satellite sleeve, managed by their own exits."""
    targets_ = {a.symbol for a in cfg.assets} | set(cfg.phase_out)
    return {s: v for s, v in values.items() if s in targets_}


def drift_table(cfg: InvestingConfig, values: dict[str, float], equity: float) -> dict[str, dict[str, float]]:
    """Allocation drift on the INVESTED portion: each holding's share of invested value vs its
    target weight. Undeployed cash is not drift; scheduled purchases deploy it. Equity shares are
    included for display ("how far am I from my targets")."""
    invested = sum(v for v in values.values() if v > 0)
    weights = {a.symbol: a.weight for a in cfg.assets}
    tg = targets(cfg)
    out: dict[str, dict[str, float]] = {}
    for sym in sorted(set(weights) | {s for s, v in values.items() if v > 0}):
        v = values.get(sym, 0.0)
        cur = v / invested if invested > 0 else 0.0
        t = weights.get(sym, 0.0)
        out[sym] = {"current": cur, "target": t, "drift": cur - t, "value": v,
                    "equity_weight": v / equity if equity > 0 else 0.0, "equity_target": tg.get(sym, 0.0),
                    "gap_value": tg.get(sym, 0.0) * equity - v}
    return out


def _split(symbol: str, side: str, notional: float, max_order: float, reason: str) -> list[Leg]:
    if notional <= 0:
        return []
    n = max(1, math.ceil(notional / max_order - 1e-9))
    return [Leg(symbol, side, notional / n, reason) for _ in range(n)]


def plan_purchase(
    cfg: InvestingConfig,
    cash: float,
    values: dict[str, float],
    min_trade: float,
    max_order: float,
    fee_rate: float = 0.0,
) -> Plan:
    """Spend cash above the reserve on the assets furthest below target (water-filling), then
    pro rata. Fee room is kept so fills never exceed cash."""
    equity = cash + sum(values.values())
    tg = targets(cfg)
    reserve = cfg.cash_reserve_pct * equity
    deployable = (cash - reserve) / (1 + fee_rate)
    plan = Plan("scheduled_purchase", drift=drift_table(cfg, values, equity))
    plan.budget = {"equity": equity, "cash": cash, "reserve_pct": cfg.cash_reserve_pct, "reserve": reserve,
                   "deployable": max(0.0, deployable), "fee_rate": fee_rate, "min_trade": min_trade,
                   "max_order": max_order, "allocation": cfg.allocation}
    if deployable < min_trade:
        plan.kind = "hold"
        plan.explanation.append(
            f"no purchase: cash above the {cfg.cash_reserve_pct:.0%} reserve is {max(0.0, deployable):,.2f}, "
            f"below the minimum trade {min_trade:,.2f}"
        )
        return plan
    deficits = {s: max(0.0, t * equity - values.get(s, 0.0)) for s, t in tg.items()}
    total_def = sum(deficits.values())
    alloc: dict[str, float] = {}
    if total_def >= deployable:
        for s, d in deficits.items():
            alloc[s] = deployable * d / total_def if total_def > 0 else 0.0
        plan.explanation.append("cash directed to underweight assets in proportion to their shortfall")
        plan.budget["method"] = "shortfall"
    else:
        rest = deployable - total_def
        tw = sum(tg.values())
        for s, d in deficits.items():
            alloc[s] = d + rest * tg[s] / tw
        plan.explanation.append("all shortfalls filled; the remainder is split by target weight")
        plan.budget["method"] = "fill_then_weights"
    plan.budget["shortfall"] = deficits
    plan.budget["alloc"] = {s: (a if a >= min_trade else 0.0) for s, a in alloc.items()}
    plan.budget["skipped"] = {s: a for s, a in alloc.items() if 0 < a < min_trade}
    for s, amt in sorted(alloc.items(), key=lambda kv: -kv[1]):
        if amt < min_trade:
            if amt > 0:
                plan.explanation.append(f"{s}: {amt:,.2f} is below the minimum trade, skipped")
            continue
        plan.legs += _split(s, "buy", amt, max_order, f"bring {s} toward its {tg[s]:.1%} target")
    if not plan.legs:
        plan.kind = "hold"
    return plan


def rebalance_check(
    cfg: InvestingConfig,
    cash: float,
    values: dict[str, float],
    calendar_due: bool,
    max_order: float,
    min_trade: float | None = None,
) -> Plan:
    """Is a rebalance due, and which trades restore the targets? Satellite holdings are left alone."""
    equity = cash + sum(values.values())
    values = core_values(cfg, values)
    table = drift_table(cfg, values, equity)
    plan = Plan("rebalance", drift=table)
    rb = cfg.rebalance
    mt = rb.min_trade if min_trade is None else min_trade
    if rb.method == "none":
        plan.kind = "hold"
        plan.explanation.append("rebalancing is switched off")
        return plan
    worst_sym, worst = max(((s, abs(r["drift"])) for s, r in table.items()), key=lambda x: x[1],
                           default=("", 0.0))
    threshold_hit = worst >= rb.drift_threshold
    leaving = [s for s in cfg.phase_out if values.get(s, 0.0) >= mt]
    triggered = (rb.method in ("threshold", "both") and threshold_hit) or (
        rb.method in ("calendar", "both") and calendar_due
    ) or (bool(leaving) and rb.allow_sells)
    if not triggered:
        plan.kind = "hold"
        plan.explanation.append(
            f"no rebalance: largest drift {worst:.2%} ({worst_sym or '-'}) is below the "
            f"{rb.drift_threshold:.0%} threshold"
            + ("" if rb.method == "threshold" else "; calendar date not reached")
        )
        return plan
    if leaving and rb.allow_sells:
        plan.explanation.append(f"selling {', '.join(leaving)}: no longer in the automatic selection")
    plan.explanation.append(
        f"rebalance due: largest drift {worst:.2%} ({worst_sym})" if threshold_hit
        else ("rebalance due: calendar date" if calendar_due else "rebalance due: phased-out assets")
    )
    sells: list[Leg] = []
    buys: list[Leg] = []
    invested = sum(r["value"] for r in table.values())
    for s, r in table.items():
        delta = (r["target"] - r["current"]) * invested
        if abs(delta) < mt:
            continue
        if delta < 0 and rb.allow_sells:
            sells += _split(s, "sell", -delta, max_order, f"trim {s} from {r['current']:.1%} to {r['target']:.1%}")
        elif delta > 0:
            buys.append(Leg(s, "buy", delta, f"raise {s} from {r['current']:.1%} to {r['target']:.1%}"))
    # Buys are funded by available cash above the reserve plus sale proceeds.
    funds = max(0.0, cash - cfg.cash_reserve_pct * equity) + sum(leg.notional for leg in sells)
    want = sum(b.notional for b in buys)
    scale = min(1.0, funds / want) if want > 0 else 0.0
    if scale < 1.0:
        plan.explanation.append(f"buys scaled to {scale:.0%}: limited by cash and sale proceeds")
    for b in buys:
        if b.notional * scale >= mt:
            plan.legs += _split(b.symbol, "buy", b.notional * scale, max_order, b.reason)
    plan.legs = sells + plan.legs  # sells first, so proceeds exist before buys
    if not plan.legs:
        plan.kind = "hold"
        plan.explanation.append("drift exists but every correcting trade is below the minimum trade")
    return plan

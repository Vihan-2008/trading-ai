"""Chronological replay of a trading-book configuration on closed candles, after costs.

Used to compare a candidate configuration with the current one out of sample before promotion,
and to measure rule changes. No look-ahead:
  * the setup is detected on bar i using only bars <= i (the same `chart()` the live scanner uses);
  * entry is at the OPEN of bar i+1, plus slippage, plus the taker fee;
  * stop/target are checked on later bars; a bar touching both counts as the STOP (conservative);
    a gap through the stop fills at the bar open (worse than the stop), never at the stop;
  * time exit at the close of the bar where max_hold is reached.
Costs: taker fee per side + slippage per side, both in basis points.
With `short` (the market's paper short limits as plain data), the mirrored short setups are traded too: sold at
the next open less slippage, stop above, target below (a bar touching both is the stop), plus the open fee and
borrowing for the hours actually held.
Results are per-trade net returns on the position (no leverage), and an equity curve that risks a
fixed fraction per trade (as the live sizing does).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from trading_ai.modes.config import TradingConfig
from trading_ai.pipeline.scout_chart import atr, chart
from trading_ai.strategies.base import Candles

WINDOW = 200  # bars handed to the setup detector (enough for EMA50 / RSI14 / ATR14 warm-up)


@dataclass
class Trade:
    symbol: str
    setup: str
    entry_ts: float
    exit_ts: float
    entry: float
    exit: float
    reason: str
    gross: float
    net: float
    stop_dist_pct: float
    direction: str = "long"


@dataclass
class ReplayResult:
    trades: list[Trade] = field(default_factory=list)
    skipped_by_cost_gate: int = 0

    def metrics(self, risk_per_trade: float = 0.005, cost_rt: float = 0.0164) -> dict[str, Any]:
        n = len(self.trades)
        if n == 0:
            return {"trades": 0, "skipped_by_cost_gate": self.skipped_by_cost_gate}
        net = np.array([t.net for t in self.trades])
        stop = np.array([max(t.stop_dist_pct, 1e-6) for t in self.trades])
        # Same sizing as the live planner (modes.trading.plan_entry): the risk budget covers the stop
        # distance PLUS round-trip costs; position capped at 100% of equity.
        frac = np.minimum(1.0, risk_per_trade / (stop + cost_rt))
        eq = np.cumprod(1 + frac * net)
        peak = np.maximum.accumulate(np.r_[1.0, eq])
        dd = float(np.max(1 - np.r_[1.0, eq] / peak))
        wins = net[net > 0]
        losses = net[net <= 0]
        return {
            "trades": n,
            "win_rate": float(len(wins) / n),
            "mean_net_per_trade": float(net.mean()),
            "median_net_per_trade": float(np.median(net)),
            "mean_gross_per_trade": float(np.mean([t.gross for t in self.trades])),
            "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) and losses.sum() < 0 else None,
            "equity_return": float(eq[-1] - 1),
            "max_drawdown": dd,
            "by_exit": {r: sum(1 for t in self.trades if t.reason == r) for r in ("stop", "target", "time")},
            "short_trades": sum(1 for t in self.trades if t.direction == "short"),
            "skipped_by_cost_gate": self.skipped_by_cost_gate,
        }

    def only(self, direction: str) -> ReplayResult:
        return ReplayResult([t for t in self.trades if t.direction == direction], self.skipped_by_cost_gate)


def replay(symbol: str, c: Candles, cfg: TradingConfig, *, fee_bps: float, slip_bps: float,
           min_reward_cost_ratio: float = 0.0, start: int = WINDOW, end: int | None = None,
           short: dict[str, float] | None = None) -> ReplayResult:
    res = ReplayResult()
    n = len(c) if end is None else min(end, len(c))
    bar_h = _interval_min(c) / 60.0
    hold = max(1, int(round(cfg.exits.max_hold_hours / bar_h)))
    cost_rt = 2 * (fee_bps + slip_bps) / 1e4
    borrow_y = float((short or {}).get("borrow_bps_per_year", 0.0)) / 1e4
    open_fee = float((short or {}).get("open_fee_bps", 0.0)) / 1e4
    i = max(start, WINDOW)
    while i < n - 1:
        window = c.slice(i + 1)
        window = Candles(*(a[-WINDOW:] for a in (window.ts, window.open, window.high, window.low, window.close,
                                                    window.volume)))
        setup = chart(symbol, window, allow_short=short is not None)
        if isinstance(setup, str) or setup.name not in cfg.setups:
            i += 1
            continue
        a = atr(window)
        raw_entry = float(c.open[i + 1])
        if setup.direction == "short":
            j = _short_trade(res, symbol, setup.name, c, i, n, hold, raw_entry, a, cfg, fee_bps, slip_bps,
                             min_reward_cost_ratio, cost_rt, borrow_y, open_fee, bar_h)
            if j is None:
                break
            i = j + 1
            continue
        stop = raw_entry - cfg.exits.stop_atr_mult * a
        target = raw_entry + cfg.exits.target_r * (raw_entry - stop)
        if stop <= 0:
            i += 1
            continue
        reward_pct = (target - raw_entry) / raw_entry
        if min_reward_cost_ratio > 0 and reward_pct < min_reward_cost_ratio * cost_rt:
            res.skipped_by_cost_gate += 1
            i += 1
            continue
        entry = raw_entry * (1 + slip_bps / 1e4)
        exit_px, reason, j = None, "time", min(n - 1, i + 1 + hold)
        for k in range(i + 1, min(n, i + 1 + hold + 1)):
            o, h, lo, cl = (float(x[k]) for x in (c.open, c.high, c.low, c.close))
            if k > i + 1 and o <= stop:
                exit_px, reason, j = o, "stop", k
                break
            if lo <= stop:
                exit_px, reason, j = stop, "stop", k
                break
            if k > i + 1 and o >= target:
                exit_px, reason, j = o, "target", k
                break
            if h >= target:
                exit_px, reason, j = target, "target", k
                break
            if k - (i + 1) >= hold:
                exit_px, reason, j = cl, "time", k
                break
        if exit_px is None:
            break  # ran out of data with a position open: excluded, not marked
        exit_net = exit_px * (1 - slip_bps / 1e4)
        gross = exit_px / raw_entry - 1
        net = (exit_net * (1 - fee_bps / 1e4)) / (entry * (1 + fee_bps / 1e4)) - 1
        res.trades.append(Trade(symbol, setup.name, float(c.ts[i + 1]), float(c.ts[j]), entry, exit_net, reason,
                                gross, net, (raw_entry - stop) / raw_entry))
        i = j + 1
    return res


def _short_trade(res: ReplayResult, symbol: str, setup: str, c: Candles, i: int, n: int, hold: int, raw_entry: float,
                 a: float, cfg: TradingConfig, fee_bps: float, slip_bps: float, gate: float, cost_rt: float,
                 borrow_y: float, open_fee: float, bar_h: float) -> int | None:
    """One short trade from bar i+1. Returns the exit bar, i (skipped), or None (data ran out while open)."""
    dist = cfg.exits.stop_atr_mult * a
    stop, target = raw_entry + dist, raw_entry - cfg.exits.target_r * dist
    if target <= 0:
        return i
    extra = open_fee + borrow_y * cfg.exits.max_hold_hours / 8760.0
    if gate > 0 and dist * cfg.exits.target_r / raw_entry < gate * (cost_rt + extra):
        res.skipped_by_cost_gate += 1
        return i
    exit_px, reason, j = None, "time", i + 1
    for k in range(i + 1, min(n, i + 1 + hold + 1)):
        o, h, lo, cl = (float(x[k]) for x in (c.open, c.high, c.low, c.close))
        if k > i + 1 and o >= stop:
            exit_px, reason, j = o, "stop", k
            break
        if h >= stop:
            exit_px, reason, j = stop, "stop", k
            break
        if k > i + 1 and o <= target:
            exit_px, reason, j = o, "target", k
            break
        if lo <= target:
            exit_px, reason, j = target, "target", k
            break
        if k - (i + 1) >= hold:
            exit_px, reason, j = cl, "time", k
            break
    if exit_px is None:
        return None
    hours = max(1, j - i) * bar_h
    proceeds = raw_entry * (1 - slip_bps / 1e4) * (1 - fee_bps / 1e4 - open_fee)
    cover = exit_px * (1 + slip_bps / 1e4) * (1 + fee_bps / 1e4)
    borrow = raw_entry * borrow_y * hours / 8760.0
    net = (proceeds - cover - borrow) / raw_entry
    res.trades.append(Trade(symbol, setup, float(c.ts[i + 1]), float(c.ts[j]), raw_entry * (1 - slip_bps / 1e4),
                            exit_px * (1 + slip_bps / 1e4), reason, raw_entry / exit_px - 1, net, dist / raw_entry,
                            "short"))
    return j


def _interval_min(c: Candles) -> float:
    if len(c) < 2:
        return 60.0
    return float(np.median(np.diff(c.ts[-50:]))) / 60.0


def compare(results: dict[str, dict[str, Any]], current: str, candidate: str, *, min_trades: int = 20,
            dd_tolerance: float = 1.10) -> dict[str, Any]:
    """Promotion criteria on HELD-OUT data after costs."""
    cur, cand = results[current], results[candidate]
    reasons = []
    ok = True
    if cand.get("trades", 0) < min_trades:
        ok = False
        reasons.append(f"candidate has {cand.get('trades', 0)} held-out trades (< {min_trades})")
    if cand.get("equity_return", -math.inf) <= cur.get("equity_return", -math.inf):
        ok = False
        reasons.append("candidate does not beat the current configuration after costs")
    if cur.get("max_drawdown") is not None and cand.get("max_drawdown", 0) > dd_tolerance * max(cur["max_drawdown"], 1e-9):
        ok = False
        reasons.append("candidate drawdown exceeds tolerance")
    return {"promote": ok, "reasons": reasons or ["beats current after costs on held-out data"],
            "criteria": {"min_trades": min_trades, "dd_tolerance": dd_tolerance}}


def as_dict(t: Trade) -> dict[str, Any]:
    return asdict(t)

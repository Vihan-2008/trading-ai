"""Versioned evaluation of trading-book configurations on stored candles (REPLAY, after costs).

Every evaluation is recorded as an immutable StrategyVersion (strategy_name "trading_book") with the
candidate config as params and the held-out comparison as `backtest`. Status:
  pending_approval - candidate beat the current config on held-out data after costs (user decides)
  rejected         - it did not (reasons recorded)
  promoted         - the user approved it: it became a new config version of the book
Rollback re-saves the previous config version as the newest version (history is never edited).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.agents.data import load_candles
from trading_ai.core.models import ModeConfig, StrategyEvent, StrategyVersion
from trading_ai.core.timeutil import now_ts
from trading_ai.evaluation.replay import ReplayResult, compare, replay
from trading_ai.modes.config import TIMEFRAME_MIN, TradingConfig, config_hash

HOLDOUT_SHARE = 0.4


def _evaluate_sync(series: dict[str, Any], cfgs: dict[str, TradingConfig], fee_bps: float,
                   slip_bps: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for label, cfg in cfgs.items():
        per: dict[str, list[ReplayResult]] = {"design": [], "holdout": []}
        for sym, c in series.items():
            cut = int(len(c) * (1 - HOLDOUT_SHARE))
            for period, (lo, hi) in {"design": (200, cut), "holdout": (cut, len(c))}.items():
                per[period].append(replay(sym, c, cfg, fee_bps=fee_bps, slip_bps=slip_bps,
                                          min_reward_cost_ratio=cfg.min_reward_cost_ratio, start=lo, end=hi))
        out[label] = {p: ReplayResult(trades=[t for r in rs for t in r.trades],
                                      skipped_by_cost_gate=sum(r.skipped_by_cost_gate for r in rs)).metrics(
            risk_per_trade=cfg.risk_per_trade_pct, cost_rt=2 * (fee_bps + slip_bps) / 1e4) for p, rs in per.items()}
    return out


async def evaluate_candidate(s: AsyncSession, book_id: str, candidate: TradingConfig, *, fee_bps: float,
                             slip_bps: float, bars: int = 3000) -> StrategyVersion:
    cur_row = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == book_id)
                               .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
    if cur_row is None:
        raise ValueError("book has no configuration")
    current = TradingConfig.model_validate(cur_row.config)
    interval = TIMEFRAME_MIN[candidate.timeframe]
    symbols = sorted(set(candidate.symbols) | set(current.symbols))
    series = {}
    for sym in symbols:
        c = await load_candles(s, sym, interval, bars)
        if len(c) >= 400:
            series[sym] = c
    results = await asyncio.to_thread(_evaluate_sync, series, {"current": current, "candidate": candidate},
                                      fee_bps, slip_bps)
    verdict = compare({k: v["holdout"] for k, v in results.items()}, "current", "candidate") if series else \
        {"promote": False, "reasons": ["not enough stored candles (need >= 400 bars per symbol)"]}
    params = candidate.model_dump()
    h = config_hash(candidate)
    existing = (await s.execute(select(StrategyVersion).where(StrategyVersion.params_hash == h))).scalars().first()
    backtest = {"book_id": book_id, "current_version": cur_row.version, "interval_min": interval,
                "symbols": list(series), "bars_per_symbol": {k: len(v) for k, v in series.items()},
                "split": f"chronological, last {HOLDOUT_SHARE:.0%} held out", "fee_bps": fee_bps,
                "slippage_bps": slip_bps, "results": results, "verdict": verdict, "label": "REPLAY"}
    status = "pending_approval" if verdict["promote"] else "rejected"
    if existing is not None:
        existing.backtest, existing.status = json.loads(json.dumps(backtest, default=float)), status
        row = existing
    else:
        row = StrategyVersion(strategy_name="trading_book", params=params, params_hash=h, status=status,
                              parent_id=None, created_at=now_ts(), created_by="user",
                              notes=f"candidate for {book_id} (current v{cur_row.version})",
                              backtest=json.loads(json.dumps(backtest, default=float)))
        s.add(row)
    await s.flush()
    s.add(StrategyEvent(ts=now_ts(), event="evaluated", version_id=row.id,
                        details={"book_id": book_id, "promote": verdict["promote"], "reasons": verdict["reasons"]}))
    return row

"""Connects a validated plan to the deterministic RISK MANAGER, using the ledger read-only.

Reads: the ledger through an agent connection (file opened mode=ro, writes refused by the authorizer).
Writes: candidate, plan, and verdict rows in the pipeline database only. Nothing here writes the ledger.
In shadow mode the verdict is a record, not an order.
"""

from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from trading_ai.pipeline import risk_manager as rm
from trading_ai.pipeline.strategist import Proposal
from trading_ai.store.guard import open_agent_connection

UNKNOWN_SECTOR = "unknown"  # no sector map exists yet, so every position sits in one capped bucket (design R3.6)


@dataclass(frozen=True)
class Verdict:
    plan_id: int
    decision: rm.Decision


def read_portfolio(
    ledger_path: str | Path,
    prices: Mapping[str, float],
    now: Callable[[], float] = time.time,
) -> rm.Portfolio:
    """Equity, exposure, and today's entries from the ledger. Marks come from the caller, never from the ledger."""
    conn = open_agent_connection(ledger_path)
    try:
        row = conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()
        if row is None:
            raise RuntimeError("ledger has no account row")
        cash = float(row[0])
        positions = conn.execute("SELECT symbol, qty FROM positions WHERE qty > 0").fetchall()
        day_start = _utc_midnight(now())
        entries_today = conn.execute(
            "SELECT COUNT(*) FROM fills WHERE side = 'buy' AND ts >= ?", (day_start,)
        ).fetchone()[0]
    finally:
        conn.close()

    values: dict[str, float] = {}
    for symbol, qty in positions:
        price = prices.get(symbol)
        if price is None or not math.isfinite(price) or price <= 0:
            raise ValueError(f"no usable mark for open position {symbol}")
        values[symbol] = float(qty) * float(price)
    holdings = sum(values.values())
    equity = cash + holdings
    if not math.isfinite(equity) or equity <= 0:
        raise ValueError("ledger equity is not usable")
    gross = holdings / equity
    return rm.Portfolio(
        equity=equity,
        cash=cash,
        gross_exposure=gross,
        positions=len(values),
        sector_exposure={UNKNOWN_SECTOR: gross} if values else {},
        cluster_exposure={},
        entries_today=int(entries_today),
        symbol_exposure=0.0,  # set per symbol by decide()
    )


def with_extra_entries(pf: rm.Portfolio, extra: int) -> rm.Portfolio:
    """Count shadow would-open entries toward the daily entry limit, alongside live fills."""
    return rm.Portfolio(
        equity=pf.equity, cash=pf.cash, gross_exposure=pf.gross_exposure, positions=pf.positions,
        sector_exposure=pf.sector_exposure, cluster_exposure=pf.cluster_exposure,
        entries_today=pf.entries_today + max(0, extra), symbol_exposure=pf.symbol_exposure,
    )


def _utc_midnight(ts: float) -> float:
    return ts - (ts % 86400)


def decide(
    pipe: sqlite3.Connection,
    *,
    candidate_id: int,
    symbol: str,
    proposal: Proposal,
    portfolio: rm.Portfolio,
    caps: rm.Caps,
    depth_usd_top10: float,
    now: float,
    symbol_value: float = 0.0,
) -> Verdict:
    """Size the plan with the deterministic risk manager and record the plan and verdict in the pipeline database."""
    stop = proposal.entry - proposal.stop_atr_multiple * proposal.atr
    target = proposal.entry + proposal.target_r * proposal.stop_atr_multiple * proposal.atr
    pipe.execute("BEGIN IMMEDIATE")
    try:
        cur = pipe.execute(
            "INSERT INTO plans (ts, candidate_id, symbol, setup, entry, stop, target, horizon_hours, cost_per_unit, "
            "validated, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'validated by strategist')",
            (now, candidate_id, symbol, proposal.setup, proposal.entry, stop, target, proposal.horizon_hours,
             proposal.cost_per_unit),
        )
        plan_id = cur.lastrowid
        if plan_id is None:
            raise RuntimeError("plan insert returned no row id")
        plan = rm.Plan(
            symbol=symbol,
            entry=proposal.entry,
            stop=stop,
            target=target,
            sector=UNKNOWN_SECTOR,
            cluster="unknown",
            cost_per_unit=proposal.cost_per_unit,
        )
        pf = rm.Portfolio(
            equity=portfolio.equity,
            cash=portfolio.cash,
            gross_exposure=portfolio.gross_exposure,
            positions=portfolio.positions,
            sector_exposure=portfolio.sector_exposure,
            cluster_exposure=portfolio.cluster_exposure,
            entries_today=portfolio.entries_today,
            symbol_exposure=symbol_value / portfolio.equity if portfolio.equity > 0 else 0.0,
        )
        decision = rm.size(plan, pf, caps, depth_usd_top10)
        pipe.execute(
            "INSERT INTO verdicts (ts, plan_id, gate, approved, notional, binding, reason) VALUES (?, ?, 'risk', ?, ?, ?, ?)",
            (now, plan_id, 1 if decision.approved else 0, decision.notional, decision.binding,
             "; ".join(decision.reasons) or "approved within all caps"),
        )
        pipe.execute("COMMIT")
    except Exception:
        pipe.execute("ROLLBACK")
        raise
    return Verdict(plan_id=int(plan_id), decision=decision)

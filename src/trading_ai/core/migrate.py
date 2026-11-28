"""Versioned schema migrations. Run by `trading-ai db-init` before any service starts.

Every step is idempotent and recorded in `schema_migrations`. New tables come from `create_all`
(additive only). Steps never drop or rewrite legacy tables: the legacy single account, its
positions and fills stay exactly as they were, and are read-only after the upgrade.

On SQLite a consistent copy of the database is written before the first pending step runs.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy import func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from trading_ai.core.models import (
    Account,
    Base,
    FillRow,
    MarketSnapshot,
    MigrationReport,
    Position,
    SchemaMigration,
)
from trading_ai.core.timeutil import now_ts

log = logging.getLogger(__name__)

Step = Callable[[AsyncConnection], Awaitable[dict[str, Any] | None]]


async def _v1_tables(conn: AsyncConnection) -> dict[str, Any]:
    await conn.run_sync(Base.metadata.create_all)
    return {"tables": sorted(Base.metadata.tables)}


async def _v2_unique_legacy_fill(conn: AsyncConnection) -> dict[str, Any]:
    """Legacy hardening: one fill per legacy intent (the old loop could double-fill under races)."""
    dupes = (
        await conn.execute(
            text("SELECT intent_id, COUNT(*) c FROM fills GROUP BY intent_id HAVING COUNT(*) > 1")
        )
    ).fetchall()
    if dupes:
        # Never delete history to make an index fit. Record and skip the constraint.
        return {"skipped": True, "duplicate_intents": [int(d[0]) for d in dupes]}
    await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_fills_intent ON fills (intent_id)"))
    return {"skipped": False}


async def legacy_snapshot(s: AsyncSession) -> dict[str, Any] | None:
    """Balances of the pre-upgrade single account, marked at the latest stored mid prices."""
    acct = await s.get(Account, 1)
    if acct is None:
        return None
    positions = [p for p in (await s.execute(select(Position))).scalars() if p.qty > 0]
    marks = {
        m.symbol: ((m.bid + m.ask) / 2, m.ts)
        for m in (await s.execute(select(MarketSnapshot))).scalars()
    }
    n_fills, fees, realized = (
        await s.execute(
            select(
                func.count(FillRow.id),
                func.coalesce(func.sum(FillRow.fee), 0.0),
                func.coalesce(func.sum(FillRow.realized_pnl), 0.0),
            )
        )
    ).one()
    pos_out = []
    mv = 0.0
    cost = 0.0
    for p in positions:
        mark, mark_ts = marks.get(p.symbol, (p.avg_price, None))
        mv += p.qty * mark
        cost += p.qty * p.avg_price
        pos_out.append(
            {
                "symbol": p.symbol,
                "qty": p.qty,
                "avg_price": p.avg_price,
                "realized_pnl": p.realized_pnl,
                "mark": mark,
                "mark_ts": mark_ts,
                "mark_source": "snapshot_mid" if mark_ts else "avg_price(no quote)",
            }
        )
    return {
        "cash": acct.cash,
        "starting_cash": acct.starting_cash,
        "peak_equity": acct.peak_equity,
        "positions": pos_out,
        "positions_market_value": mv,
        "positions_cost_basis": cost,
        "equity_marked": acct.cash + mv,
        "fills": int(n_fills),
        "fees_total": float(fees),
        "realized_total": float(realized),
        # Ledger invariant of the legacy account (fees in basis):
        # cash + cost_basis == starting_cash + realized
        "invariant_gap": acct.cash + cost - (acct.starting_cash + sum(p.realized_pnl for p in positions)),
    }


async def _v3_legacy_report(conn: AsyncConnection) -> dict[str, Any]:
    s = AsyncSession(bind=conn)
    try:
        existing = (
            await s.execute(select(MigrationReport.id).where(MigrationReport.kind == "legacy_account"))
        ).first()
        if existing:
            return {"report_id": existing[0], "note": "already recorded"}
        before = await legacy_snapshot(s)
        has_data = bool(before and (before["fills"] or before["positions"]))
        row = MigrationReport(
            ts=now_ts(),
            kind="legacy_account",
            status="pending_assignment" if has_data else "empty",
            before=before or {},
        )
        s.add(row)
        await s.flush()
        rid = row.id
        await s.commit()
        return {"report_id": rid, "has_data": has_data}
    finally:
        await s.close()


async def _v4_smart_money_tables(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: politician trades, 13F holdings and the per-symbol smart-money signal."""
    names = ("disclosure_reports", "politician_trades", "institution_filings", "institution_holdings",
             "smart_signals")
    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in names]))
    return {"tables": list(names)}


async def _v5_reread_13f(conn: AsyncConnection) -> dict[str, Any]:
    """13F holdings are a re-downloadable cache keyed by ticker. The issuer-name -> ticker matching
    improved (more SEC abbreviations, cut-off names, reordered words), and quarters matched with
    different rules would make newly matched stocks look like new buying: clear the cache so the
    smart-money service reads both quarters again with the same rules."""
    holdings = (await conn.execute(text("DELETE FROM institution_holdings"))).rowcount
    filings = (await conn.execute(text("DELETE FROM institution_filings"))).rowcount
    return {"holdings_cleared": holdings, "filings_cleared": filings}


async def _v6_short_selling(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: the borrow-charge table and the open/close effect of each fill (backfilled from the side:
    before short selling every buy opened and every sell closed). No existing value changes."""
    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables["borrow_charges"]]))
    cols = await conn.run_sync(lambda c: {x["name"] for x in inspect(c).get_columns("paper_fills")})
    if "effect" not in cols:
        await conn.execute(text("ALTER TABLE paper_fills ADD COLUMN effect VARCHAR(8)"))
    n = (await conn.execute(text(
        "UPDATE paper_fills SET effect = CASE WHEN side = 'buy' THEN 'open' ELSE 'close' END "
        "WHERE effect IS NULL"))).rowcount
    return {"tables": ["borrow_charges"], "fills_backfilled": n}


async def _v7_lab_gate(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: the Strategy Lab's run ledger and the findings it tracks on new bars."""
    names = ("lab_trials", "lab_findings")
    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in names]))
    return {"tables": list(names)}


async def _v8_lab_sleeve(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: ownership, fills and live marks of the Lab's paper sleeve, and its per-market on/off."""
    names = ("lab_positions", "lab_fills", "lab_marks", "lab_mode_requests")
    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in names]))
    return {"tables": list(names)}


async def _v9_fund_layer(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: the owner's fund settings per market and the fund layer's running state (split, brake)."""
    names = ("fund_configs", "fund_state")
    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in names]))
    return {"tables": list(names)}


def _columns(c: Any, table: str) -> set[str]:
    return {x["name"] for x in inspect(c).get_columns(table)}


async def _v10_lab_pairs(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: the frozen pairs of a pairs finding, and which Lab finding a borrow charge belongs to. Pairs findings
    still waiting for (or holding) a forward confirmation re-run the same frozen forward test, now counting a pair
    trade once instead of once per leg; a pass then stores the pairs it trades."""
    added = []
    for table, col, ddl in (("lab_findings", "pairs", "JSON"), ("borrow_charges", "finding_id", "INTEGER")):
        cols = await conn.run_sync(_columns, table)
        if col not in cols:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
            added.append(f"{table}.{col}")
    n = (await conn.execute(text(
        "UPDATE lab_findings SET state = 'candidate', checks = '{}', confirmed_at = NULL "
        "WHERE tool = 'pairs' AND state IN ('candidate', 'confirmed') AND pairs IS NULL"))).rowcount
    return {"columns": added, "pairs_findings_rechecked": n}


async def _v11_live_view(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: the read-only projection the real-money executor publishes, and the dashboard's halt requests."""
    from trading_ai.core.models import LIVE_VIEW_TABLES

    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in LIVE_VIEW_TABLES]))
    return {"tables": list(LIVE_VIEW_TABLES)}


async def _v13_live_sell(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: real-money sell requests (verified by the executor) and the sell status in the projection."""
    from trading_ai.core.models import LIVE_SELL_TABLES

    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in LIVE_SELL_TABLES]))
    added = []
    if "sell" not in await conn.run_sync(_columns, "live_view_books"):
        await conn.execute(text("ALTER TABLE live_view_books ADD COLUMN sell JSON"))
        added.append("live_view_books.sell")
    return {"tables": list(LIVE_SELL_TABLES), "columns": added}


async def _v12_user_goal(conn: AsyncConnection) -> dict[str, Any]:
    """Additive: the owner's monthly goal (user data, kept across updates) and the trading scan tally."""
    from trading_ai.core.models import GOAL_TABLES

    await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in GOAL_TABLES]))
    return {"tables": list(GOAL_TABLES)}


STEPS: list[tuple[int, str, Step]] = [
    (1, "create v2 tables (books, orders, fills, desk, jobs, forecasts)", _v1_tables),
    (2, "unique legacy fill per intent", _v2_unique_legacy_fill),
    (3, "snapshot legacy account for reconciliation", _v3_legacy_report),
    (4, "create smart-money tables (politician trades, 13F holdings, signals)", _v4_smart_money_tables),
    (5, "re-read 13F holdings with the improved ticker matching", _v5_reread_13f),
    (6, "paper short selling: borrow charges and fill effects", _v6_short_selling),
    (7, "Strategy Lab gate: run ledger and tracked findings", _v7_lab_gate),
    (8, "Strategy Lab sleeve: ownership, fills, live marks, on/off", _v8_lab_sleeve),
    (9, "fund layer: sleeve split settings and drawdown brake state", _v9_fund_layer),
    (10, "Lab pair trades: frozen pairs and borrow per finding", _v10_lab_pairs),
    (11, "real money: read-only projection and halt requests", _v11_live_view),
    (12, "monthly goal (user data) and trading scan tally", _v12_user_goal),
    (13, "real money: sell requests with a one-time code", _v13_live_sell),
]


async def pending_steps(engine: AsyncEngine) -> list[int]:
    async with engine.begin() as conn:
        await conn.run_sync(SchemaMigration.__table__.create, checkfirst=True)  # type: ignore[attr-defined]
        done = {r[0] for r in (await conn.execute(select(SchemaMigration.version))).fetchall()}
    return [v for v, _, _ in STEPS if v not in done]


async def backup_sqlite(engine: AsyncEngine, backup_dir: Path) -> Path | None:
    if engine.dialect.name != "sqlite":
        return None
    db = engine.url.database
    if not db or db == ":memory:" or not Path(db).exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"pre-migration-{int(now_ts())}.db"
    async with engine.connect() as conn:
        # VACUUM INTO writes a consistent, compacted copy while other readers keep running.
        await conn.exec_driver_sql(f"VACUUM INTO '{dest.as_posix()}'")
    return dest


async def run_migrations(engine: AsyncEngine, backup_dir: Path | None = None) -> list[dict[str, Any]]:
    todo = await pending_steps(engine)
    applied: list[dict[str, Any]] = []
    if not todo:
        return applied
    has_legacy = False
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        has_legacy = "account" in tables
    if has_legacy and backup_dir is not None:
        path = await backup_sqlite(engine, backup_dir)
        if path:
            log.info("database backed up to %s before migration", path)
    for version, name, step in STEPS:
        if version not in todo:
            continue
        async with engine.begin() as conn:
            details = await step(conn)
        async with engine.begin() as conn:
            await conn.execute(
                SchemaMigration.__table__.insert().values(  # type: ignore[attr-defined]
                    version=version, name=name, applied_at=now_ts(), details=details
                )
            )
        log.info("migration %d applied: %s", version, name)
        applied.append({"version": version, "name": name, "details": details})
    return applied

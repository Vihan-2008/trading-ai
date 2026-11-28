"""Async database engine/session helpers that work with both SQLite and PostgreSQL."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from trading_ai.core.models import AGENT_WRITABLE_TABLES, Base

log = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]


def make_engine(url: str) -> AsyncEngine:
    if url.startswith("sqlite"):
        m = re.match(r"sqlite\+aiosqlite:///(.+)", url)
        if m and m.group(1) != ":memory:":
            Path(m.group(1)).parent.mkdir(parents=True, exist_ok=True)
        engine = create_async_engine(url, connect_args={"timeout": 30})

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_conn: Any, _rec: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()

        return engine
    return create_async_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def make_session_factory(engine: AsyncEngine) -> SessionFactory:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(
    engine: AsyncEngine, agent_role: str | None = None, backup_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Create tables, run versioned migrations, then apply restricted grants (PostgreSQL)."""
    from trading_ai.core.migrate import run_migrations

    if backup_dir is None:
        # Fresh tables first only when there is nothing to back up; migrations back up otherwise.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    applied = await run_migrations(engine, backup_dir)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if agent_role and engine.dialect.name == "postgresql":
            if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", agent_role):
                raise ValueError("invalid agent role name")
            await conn.execute(text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {agent_role}"))
            for table in AGENT_WRITABLE_TABLES:
                if table == "paper_orders":  # the desk proposes orders; only the ledger changes them
                    await conn.execute(text(f"GRANT INSERT ON {table} TO {agent_role}"))
                    await conn.execute(text(f"REVOKE UPDATE ON {table} FROM {agent_role}"))
                else:
                    await conn.execute(text(f"GRANT INSERT, UPDATE ON {table} TO {agent_role}"))
            await conn.execute(
                text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {agent_role}")
            )
            log.info("applied restricted grants for role %s", agent_role)
    return applied


def _insert_for(session: AsyncSession, table: Any) -> Any:
    name = session.get_bind().dialect.name
    if name == "postgresql":
        return postgresql.insert(table)
    return sqlite.insert(table)


async def upsert(
    session: AsyncSession,
    model: Any,
    rows: Sequence[dict[str, Any]],
    index_elements: Sequence[str],
    update_cols: Sequence[str] | None = None,
) -> None:
    if not rows:
        return
    stmt = _insert_for(session, model).values(list(rows))
    if update_cols:
        stmt = stmt.on_conflict_do_update(
            index_elements=list(index_elements),
            set_={c: getattr(stmt.excluded, c) for c in update_cols},
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=list(index_elements))
    await session.execute(stmt)


async def insert_ignore(
    session: AsyncSession, model: Any, row: dict[str, Any], index_elements: Sequence[str]
) -> bool:
    """Insert a row, ignoring conflicts. Returns True if a row was inserted."""
    stmt = (
        _insert_for(session, model)
        .values(row)
        .on_conflict_do_nothing(index_elements=list(index_elements))
    )
    res = await session.execute(stmt)
    return bool(getattr(res, "rowcount", 0))

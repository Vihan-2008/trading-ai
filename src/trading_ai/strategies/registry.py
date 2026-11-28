"""Versioned strategy registry with champion/challenger status and safe rollback."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.models import StrategyEvent, StrategyVersion
from trading_ai.core.timeutil import now_ts
from trading_ai.strategies.base import STRATEGIES, build_strategy, params_hash

CHAMPION = "champion"
CHALLENGER = "challenger"
PENDING_APPROVAL = "pending_approval"
RETIRED = "retired"
REJECTED = "rejected"
ROLLED_BACK = "rolled_back"


async def log_event(
    s: AsyncSession, event: str, version_id: int | None, details: dict[str, Any] | None = None
) -> None:
    s.add(StrategyEvent(ts=now_ts(), event=event, version_id=version_id, details=details))


async def get_champion(s: AsyncSession) -> StrategyVersion | None:
    return (
        await s.execute(select(StrategyVersion).where(StrategyVersion.status == CHAMPION))
    ).scalar()


async def get_by_hash(s: AsyncSession, h: str) -> StrategyVersion | None:
    return (
        await s.execute(select(StrategyVersion).where(StrategyVersion.params_hash == h))
    ).scalar()


async def list_versions(
    s: AsyncSession, statuses: tuple[str, ...] | None = None
) -> list[StrategyVersion]:
    q = select(StrategyVersion).order_by(StrategyVersion.id)
    if statuses:
        q = q.where(StrategyVersion.status.in_(statuses))
    return list((await s.execute(q)).scalars())


async def create_version(
    s: AsyncSession,
    strategy_name: str,
    params: dict[str, Any],
    *,
    status: str,
    created_by: str,
    parent_id: int | None = None,
    notes: str | None = None,
    backtest: dict[str, Any] | None = None,
) -> tuple[StrategyVersion, bool]:
    """Validate and insert an immutable version. Returns (version, created)."""
    if strategy_name not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy_name}")
    clean = build_strategy(strategy_name, params).params
    h = params_hash(strategy_name, clean)
    existing = await get_by_hash(s, h)
    if existing:
        return existing, False
    v = StrategyVersion(
        strategy_name=strategy_name,
        params=clean,
        params_hash=h,
        status=status,
        parent_id=parent_id,
        created_at=now_ts(),
        created_by=created_by,
        notes=notes,
        backtest=backtest,
    )
    s.add(v)
    await s.flush()
    await log_event(s, "created", v.id, {"status": status, "by": created_by})
    return v, True


async def ensure_default_champion(s: AsyncSession, default_strategy: str) -> StrategyVersion:
    champ = await get_champion(s)
    if champ:
        return champ
    cls = STRATEGIES[default_strategy]
    v, _ = await create_version(
        s,
        default_strategy,
        cls.default_params(),
        status=CHAMPION,
        created_by="system",
        notes="initial default champion",
    )
    v.status = CHAMPION
    v.promoted_at = now_ts()
    await log_event(s, "promoted", v.id, {"reason": "initial champion"})
    return v


async def promote(s: AsyncSession, version_id: int, reason: str, by: str) -> StrategyVersion:
    v = await s.get(StrategyVersion, version_id)
    if v is None:
        raise ValueError(f"version {version_id} not found")
    if v.status not in (CHALLENGER, PENDING_APPROVAL, RETIRED):
        raise ValueError(f"version {version_id} has status {v.status}; cannot promote")
    current = await get_champion(s)
    if current:
        current.status = RETIRED
    v.status = CHAMPION
    v.replaced_version_id = current.id if current else None
    v.promoted_at = now_ts()
    await log_event(
        s,
        "promoted",
        v.id,
        {"reason": reason, "by": by, "replaced": current.id if current else None},
    )
    return v


async def rollback(s: AsyncSession, reason: str, by: str) -> StrategyVersion | None:
    """Reinstate the version the current champion replaced. Returns the reinstated version."""
    current = await get_champion(s)
    if current is None or current.replaced_version_id is None:
        return None
    prev = await s.get(StrategyVersion, current.replaced_version_id)
    if prev is None:
        return None
    current.status = ROLLED_BACK
    prev.status = CHAMPION
    prev.promoted_at = now_ts()
    # keep the chain so a further rollback goes to whatever prev replaced
    await log_event(
        s, "rolled_back", current.id, {"reason": reason, "by": by, "reinstated": prev.id}
    )
    return prev


async def set_status(s: AsyncSession, version_id: int, status: str, reason: str, by: str) -> None:
    v = await s.get(StrategyVersion, version_id)
    if v is None:
        raise ValueError(f"version {version_id} not found")
    if v.status == CHAMPION:
        raise ValueError(
            "cannot change the champion's status directly; promote or rollback instead"
        )
    v.status = status
    await log_event(s, status, v.id, {"reason": reason, "by": by})

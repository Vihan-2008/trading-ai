"""Persisted job queue with leases.

enqueue() is idempotent on `key`. claim() atomically takes a queued job, or a running job whose
lease expired (its worker died). A job is acknowledged with complete(); a crash before that simply
lets the lease expire and the job runs again. Jobs must therefore be idempotent, which the desk
guarantees by reusing stored agent steps and by order idempotency keys.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select, update

from trading_ai.core.db import SessionFactory, insert_ignore
from trading_ai.core.models import Job
from trading_ai.core.timeutil import now_ts


async def enqueue(sf: SessionFactory, kind: str, key: str, payload: dict[str, Any] | None = None,
                  run_after: float | None = None, max_attempts: int = 5) -> bool:
    now = now_ts()
    async with sf() as s:
        created = await insert_ignore(s, Job, {
            "kind": kind, "key": key, "payload": payload or {}, "status": "queued", "attempts": 0,
            "max_attempts": max_attempts, "run_after": run_after or now, "created_at": now, "updated_at": now,
        }, ["key"])
        await s.commit()
    return created


async def claim(sf: SessionFactory, worker: str, lease_s: float, kinds: tuple[str, ...] | None = None,
                now: float | None = None) -> Job | None:
    now = now or now_ts()
    async with sf() as s:
        q = select(Job.id).where(
            Job.run_after <= now,
            or_(Job.status == "queued", (Job.status == "running") & (Job.lease_until < now)),
            Job.attempts < Job.max_attempts,
        ).order_by(Job.run_after, Job.id).limit(10)
        if kinds:
            q = q.where(Job.kind.in_(kinds))
        for jid in list((await s.execute(q)).scalars()):
            res = await s.execute(
                update(Job).where(
                    Job.id == jid,
                    or_(Job.status == "queued", (Job.status == "running") & (Job.lease_until < now)),
                ).values(status="running", lease_owner=worker, lease_until=now + lease_s,
                         attempts=Job.attempts + 1, updated_at=now)
            )
            if res.rowcount == 1:  # type: ignore[attr-defined]
                await s.commit()
                return await s.get(Job, jid)
        await s.rollback()
    return None


async def complete(sf: SessionFactory, job_id: int, worker: str, result: dict[str, Any] | None = None) -> bool:
    async with sf() as s:
        res = await s.execute(update(Job).where(Job.id == job_id, Job.lease_owner == worker).values(
            status="done", result=result, lease_until=None, updated_at=now_ts()))
        await s.commit()
        return res.rowcount == 1  # type: ignore[attr-defined]


async def fail(sf: SessionFactory, job: Job, worker: str, error: str, backoff_s: float) -> None:
    now = now_ts()
    dead = job.attempts >= job.max_attempts
    async with sf() as s:
        await s.execute(update(Job).where(Job.id == job.id, Job.lease_owner == worker).values(
            status="dead" if dead else "queued", last_error=error[:500], lease_until=None,
            run_after=now + backoff_s, updated_at=now))
        did = (job.payload or {}).get("decision_id")
        if dead and did is not None:
            from trading_ai.core.models import Decision

            await s.execute(update(Decision).where(Decision.id == int(did),
                                                   Decision.status.in_(("queued", "running"))).values(
                status="failed", final={"rationale": f"gave up after {job.attempts} attempts: {error[:200]}"},
                decided_at=now))
        await s.commit()


async def snooze(sf: SessionFactory, job: Job, worker: str, seconds: float) -> None:
    """Re-queue a job that is waiting on something external (not a failure: attempts are refunded)."""
    now = now_ts()
    async with sf() as s:
        await s.execute(update(Job).where(Job.id == job.id, Job.lease_owner == worker).values(
            status="queued", lease_until=None, run_after=now + seconds, attempts=Job.attempts - 1, updated_at=now))
        await s.commit()

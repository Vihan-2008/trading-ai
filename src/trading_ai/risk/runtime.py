"""The risk process: legacy single-account loop (until migrated) + the v2 ledger for books."""

from __future__ import annotations

import asyncio
import logging

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Account
from trading_ai.core.ops import beat, flag_active, report_incident
from trading_ai.markets.fees import FeeSchedules
from trading_ai.risk.auto_allocator import AutoAllocator
from trading_ai.risk.ledger_service import LEGACY_MIGRATED, SERVICE, LedgerService
from trading_ai.risk.limits import RiskLimits
from trading_ai.risk.service import RiskService

log = logging.getLogger(__name__)


async def run_risk_process(cfg: AppConfig, sf: SessionFactory, limits: RiskLimits, digest: str,
                           fees: FeeSchedules) -> None:
    legacy = RiskService(cfg, sf, limits, digest)
    ledger = LedgerService(cfg, sf, limits, digest, fees)
    sm = cfg.smart_money
    allocator = AutoAllocator(sf, limits, tip_weight=sm.pick_weight if sm.enabled else 0.0,
                              repick_days=sm.repick_days)
    log.info("risk service started; limits sha256=%s; ledger worker %s", digest, ledger.worker_id)
    errors = 0
    while True:
        info: dict[str, object] = {"limits_hash": digest[:12]}
        try:
            async with sf() as s:
                migrated = await flag_active(s, LEGACY_MIGRATED)
                has_legacy = migrated or (await s.get(Account, 1)) is not None
            if not migrated and has_legacy:
                # The pre-upgrade account keeps its protective exits until the user assigns it to a book.
                await legacy.portfolio_checks()
                await legacy.enqueue_protective_exits()
                info["legacy_processed"] = await legacy.process_pending()
            info.update(await ledger.step())
            picked = await allocator.maybe_step()
            if picked:
                info["auto_select"] = picked
            info["legacy"] = "migrated" if migrated else ("active (awaiting assignment)" if has_legacy else "none")
            errors = 0
            await beat(sf, SERVICE, info=info)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            errors += 1
            await report_incident(sf, SERVICE, "error", "risk_loop_error", str(e)[:2000])
            await asyncio.sleep(min(60, 2**errors))
        await asyncio.sleep(cfg.schedule.risk_loop_seconds)


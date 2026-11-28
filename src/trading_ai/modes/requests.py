"""Write *requests* the ledger service applies: configs, controls, cash movements.

Used by the API (user actions) and the scheduler (contributions). Nothing here changes a balance.
Every request carries an idempotency key, so a retried HTTP call or scheduler run is harmless.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.db import insert_ignore
from trading_ai.core.models import BookControl, CashMovement, FundConfig, LabModeRequest, ModeConfig
from trading_ai.core.timeutil import now_ts
from trading_ai.fund.config import FundConfigModel, fund_config_hash
from trading_ai.markets.catalog import is_live_book_id
from trading_ai.modes.config import ModeConfigModel, config_hash

SETUP_STATE = "setup"


def _paper_only(*book_ids: str) -> None:
    """Requests are for paper books. A real-money book id is refused before anything is written."""
    for b in book_ids:
        if is_live_book_id(b):
            raise ValueError(f"{b} is a real-money book; it cannot be changed from here")


async def save_config(s: AsyncSession, book_id: str, cfg: ModeConfigModel, by: str, note: str | None = None
                      ) -> ModeConfig:
    """Append a new config version (configs are never edited in place)."""
    _paper_only(book_id)
    latest = (await s.execute(
        select(ModeConfig).where(ModeConfig.book_id == book_id).order_by(ModeConfig.version.desc()).limit(1)
    )).scalars().first()
    h = config_hash(cfg)
    if latest is not None and latest.config_hash == h:
        return latest
    row = ModeConfig(book_id=book_id, version=(latest.version + 1) if latest else 1, config=cfg.model_dump(),
                     config_hash=h, created_at=now_ts(), created_by=by, note=note)
    s.add(row)
    await s.flush()
    return row


async def request_control(s: AsyncSession, book_id: str, action: str, by: str, flatten: bool = False) -> int:
    _paper_only(book_id)
    row = BookControl(book_id=book_id, action=action, flatten=flatten, requested_at=now_ts(),
                      requested_by=by, status="pending")
    s.add(row)
    await s.flush()
    return row.id


async def request_movement(s: AsyncSession, key: str, book_id: str, kind: str, amount: float, by: str,
                           reason: str | None = None) -> bool:
    """Contribution (+), capital removal (-) or initial allocation. Returns False if `key` was used."""
    _paper_only(book_id)
    return await insert_ignore(s, CashMovement, {
        "idempotency_key": key, "book_id": book_id, "kind": kind, "amount": float(amount),
        "status": "pending", "requested_by": by, "requested_at": now_ts(), "reason": reason,
    }, ["idempotency_key"])


async def request_transfer(s: AsyncSession, key: str, src: str, dst: str, amount: float, by: str,
                           fx_spread_bps: float = 25.0) -> str:
    """Move cash between two books. Same currency: 1:1. USD<->INR: reference rate minus a spread."""
    _paper_only(src, dst)
    tid = f"tr-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:16]}"
    ts = now_ts()
    await insert_ignore(s, CashMovement, {
        "idempotency_key": f"{key}:out", "book_id": src, "kind": "transfer_out", "amount": -abs(amount),
        "transfer_id": tid, "status": "pending", "requested_by": by, "requested_at": ts,
    }, ["idempotency_key"])
    await insert_ignore(s, CashMovement, {
        "idempotency_key": f"{key}:in", "book_id": dst, "kind": "transfer_in", "amount": abs(amount),
        "transfer_id": tid, "fx": {"spread_bps": fx_spread_bps}, "status": "pending", "requested_by": by,
        "requested_at": ts,
    }, ["idempotency_key"])
    return tid


async def lab_mode(s: AsyncSession, market: str) -> str:
    """Lab trading for a market: auto (the default, also when nothing was ever saved) or off. Newest wins."""
    from trading_ai.modes.lab_sleeve import DEFAULT_MODE, MODES

    m = (await s.execute(select(LabModeRequest.mode).where(LabModeRequest.market == market)
                         .order_by(LabModeRequest.id.desc()).limit(1))).scalar()
    return m if m in MODES else DEFAULT_MODE


async def request_lab_mode(s: AsyncSession, market: str, mode: str, by: str) -> LabModeRequest:
    """Whether confirmed Lab findings may trade in `market` (auto) or not (off). The ledger closes Lab holdings
    and sweeps their cash back when it is off."""
    from trading_ai.modes.lab_sleeve import MARKETS, MODES

    if market not in MARKETS or mode not in MODES:
        raise ValueError(f"Lab trading is {'/'.join(MODES)} for {', '.join(MARKETS)}")
    row = LabModeRequest(market=market, mode=mode, requested_by=by, requested_at=now_ts())
    s.add(row)
    await s.flush()
    return row


async def fund_config(s: AsyncSession, market: str) -> FundConfigModel:
    """The market's fund settings: the newest saved version, or the automatic defaults."""
    row = (await s.execute(select(FundConfig).where(FundConfig.market == market)
                           .order_by(FundConfig.version.desc()).limit(1))).scalars().first()
    return FundConfigModel.model_validate(row.config) if row else FundConfigModel()


async def save_fund_config(s: AsyncSession, market: str, cfg: FundConfigModel, by: str, note: str | None = None
                           ) -> FundConfig:
    """Append a new fund settings version for `market` (never edited in place)."""
    latest = (await s.execute(select(FundConfig).where(FundConfig.market == market)
                              .order_by(FundConfig.version.desc()).limit(1))).scalars().first()
    h = fund_config_hash(cfg)
    if latest is not None and latest.config_hash == h:
        return latest
    row = FundConfig(market=market, version=(latest.version + 1) if latest else 1, config=cfg.model_dump(),
                     config_hash=h, created_at=now_ts(), created_by=by, note=note)
    s.add(row)
    await s.flush()
    return row


async def request_setup(s: AsyncSession, setup_id: str, books: list[dict[str, Any]], by: str = "user") -> None:
    """books: [{book_id, capital, config: ModeConfigModel}] -> config v1, enable, initial allocation."""
    for b in books:
        await save_config(s, b["book_id"], b["config"], by, note="initial setup")
        await request_control(s, b["book_id"], "enable", by)
        if b.get("capital", 0) > 0:
            await request_movement(s, f"setup:{setup_id}:{b['book_id']}", b["book_id"], "initial_allocation",
                                   float(b["capital"]), by, "paper capital allocated at setup")

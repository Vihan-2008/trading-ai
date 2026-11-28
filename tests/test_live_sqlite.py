"""The executor beside the paper ledger on one SQLite file (the small server, docs/LIVE_RUNBOOK.md section 3).

Two engines on one file, as two containers would have: the ledger fills orders while the executor answers a halt
request, copies fills and writes its projection. Neither side may hit a lock error, every order fills exactly once,
and the book's identity holds.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from tests.test_live import Clock as LiveClock
from tests.test_live import make
from tests.v2_helpers import Clock, investing_cfg, ledger, set_crypto, setup_books
from trading_ai.core.db import make_engine, make_session_factory
from trading_ai.core.models import (
    Book,
    BookPosition,
    Heartbeat,
    LiveHaltRequest,
    PaperFill,
    PaperOrder,
)


async def _orders(sf: Any, n: int, now: float) -> list[int]:
    ids = []
    async with sf() as s:
        for i in range(n):
            o = PaperOrder(idempotency_key=f"lk{i}", book_id="investing:crypto", symbol="BTC/USD", side="buy",
                           purpose="entry", notional=10.0, status="pending", created_by="test", created_at=now,
                           conditions={})
            s.add(o)
            await s.flush()
            ids.append(o.id)
        await s.commit()
    return ids


async def _halt_request(sf: Any, now: float) -> None:
    async with sf() as s:
        s.add(LiveHaltRequest(scope="all", requested_by="user", requested_at=now, status="pending"))
        await s.commit()


@pytest.mark.parametrize("n", [1, 30])  # the ledger alone rejects past 40 such orders (its own rule)
async def test_executor_and_ledger_share_one_sqlite_file(cfg: Any, sf: Any, tmp_path: Path, n: int) -> None:
    clock = Clock()
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 5000, "config": investing_cfg({"BTC/USD": 1.0})}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()  # applies the setup
    second = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")  # the executor's own engine, as in its container
    try:
        xsf = make_session_factory(second)
        lclock = LiveClock()
        async with xsf() as s:
            await s.merge(Heartbeat(service="risk", ts=lclock(), pid=1, status="ok"))
            await s.commit()
        ex = make(xsf, tmp_path, lclock)
        await ex.step()
        oids = await _orders(sf, n, clock())
        await _halt_request(sf, clock())

        async def executor_loops() -> None:
            for _ in range(5):
                await ex.step()
                await asyncio.sleep(0)

        # The ledger fills one order at a time (process_orders), the executor loops beside it on its own engine.
        filled, _ = await asyncio.gather(led.process_orders(), executor_loops())
        assert filled == n
        async with sf() as s:
            fills = (await s.execute(select(PaperFill.order_id, func.count()).group_by(PaperFill.order_id))).all()
            assert sorted(o for o, _ in fills) == sorted(oids) and all(c == 1 for _, c in fills)
            book = await s.get(Book, "investing:crypto")
            held = sum(p.qty * p.avg_price for p in (await s.execute(select(BookPosition).where(
                BookPosition.book_id == "investing:crypto"))).scalars())
            assert book.cash + held == pytest.approx(book.net_contributed + book.realized_pnl)
            assert (await s.execute(select(LiveHaltRequest.status))).scalar() == "applied"
        assert any(h.scope == "all" for h in ex.journal.active_halts())
    finally:
        await second.dispose()


def test_a_missing_sqlite_file_is_refused_and_nothing_is_created(tmp_path: Path) -> None:
    from trading_ai.live.cli import main_database

    missing = tmp_path / "data" / "trading_ai.db"
    with pytest.raises(SystemExit, match="does not exist"):
        main_database(f"sqlite+aiosqlite:///{missing}")
    assert not missing.parent.exists()
    (tmp_path / "ok.db").write_bytes(b"")
    assert main_database(f"sqlite+aiosqlite:///{tmp_path / 'ok.db'}").endswith("ok.db")
    assert main_database("postgresql+asyncpg://u@db:5432/x").startswith("postgresql")

"""Paper Reset and Remove: the owner's fresh start, applied only by the ledger, in one transaction.

Covers the acceptance criteria of the reset design: archive by re-keying (ids never reused), identity after a
reset, Lab money folded back, claimed orders defer the reset, pre-reset decisions are refused, removed books are
never recreated, the fund brake does not move, the API's typed-word and single-pending guards, no archived id in
any payload, and the real-money executor halting (never selling) when its paper book is reset.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from tests.v2_helpers import (
    ROOT,
    Clock,
    investing_cfg,
    ledger,
    set_crypto,
    setup_books,
    trading_cfg,
)
from trading_ai.api.app import create_app
from trading_ai.api.v2 import V2Context
from trading_ai.core.archive import archive_id
from trading_ai.core.models import (
    Book,
    BookControl,
    BookPosition,
    CashMovement,
    Decision,
    FundState,
    ModeConfig,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.desk.budget import Budget
from trading_ai.modes.requests import request_control, request_movement
from trading_ai.risk.book_reset import _rebase_fund
from trading_ai.risk.limits import load_limits

H = {"X-Trading-AI": "1"}
INV, TR = "investing:crypto", "trading:crypto"


@pytest.fixture
def clock() -> Clock:
    return Clock(time.time())


async def _order(sf: Any, key: str, book: str, side: str = "buy", *, notional: float | None = 1000.0,
                 qty: float | None = None, conditions: dict[str, Any] | None = None, decision_id: int | None = None,
                 status: str = "pending", reduce_only: bool = False, purpose: str = "entry") -> int:
    async with sf() as s:
        o = PaperOrder(idempotency_key=key, book_id=book, symbol="BTC/USD", side=side, purpose=purpose,
                       notional=notional, qty=qty, reduce_only=reduce_only, status=status, created_by="test",
                       created_at=time.time(), conditions=conditions or {}, decision_id=decision_id)
        s.add(o)
        await s.commit()
        return int(o.id)


async def _control(sf: Any, book: str, action: str) -> int:
    async with sf() as s:
        cid = await request_control(s, book, action, "test")
        await s.commit()
        return cid


async def _two_books_with_trades(cfg: Any, sf: Any, clock: Clock) -> Any:
    await setup_books(sf, [
        {"book_id": INV, "capital": 6000, "config": investing_cfg({"BTC/USD": 1.0})},
        {"book_id": TR, "capital": 4000, "config": trading_cfg(["BTC/USD"])},
    ])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "inv-1", INV, notional=3000, purpose="scheduled_buy")
    await _order(sf, "tr-1", TR, conditions={"stop_price": 45_000, "target_price": 60_000})
    await led.step()
    clock.advance(60)
    await set_crypto(sf, "BTC/USD", 52_000, clock())
    await led.step()
    return led


async def test_reset_starts_again_from_the_money_put_in_and_archives_history(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    async with sf() as s:
        max_fill = (await s.execute(select(func.max(PaperFill.id)))).scalar()
        max_order = (await s.execute(select(func.max(PaperOrder.id)))).scalar()
        tr_fills = (await s.execute(select(func.count(PaperFill.id)).where(PaperFill.book_id == TR))).scalar()
    assert tr_fills == 1
    pending = await _order(sf, "tr-2", TR, conditions={"max_price": 1.0})  # deferred: stays pending
    await led.step()
    cid = await _control(sf, TR, "reset")
    await led.step()

    arch = archive_id(cid, TR)
    async with sf() as s:
        ctl = await s.get(BookControl, cid)
        assert ctl.status == "applied", ctl.effects
        b = await s.get(Book, TR)
        assert b.cash == b.net_contributed == pytest.approx(4000) and b.realized_pnl == 0 and b.fees_paid == 0
        assert b.status == "active"  # status is kept
        assert (await s.execute(select(BookPosition).where(BookPosition.book_id == TR))).first() is None
        assert (await s.get(PaperOrder, pending)).status == "cancelled"
        assert (await s.execute(select(func.count(PaperFill.id)).where(PaperFill.book_id == arch))).scalar() == 1
        assert (await s.execute(select(func.count(PaperFill.id)).where(PaperFill.book_id == TR))).scalar() == 0
        protective = list((await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.book_id == arch))).scalars())
        assert protective and all(p.status in ("cancelled", "done") for p in protective)
        opening = (await s.execute(select(CashMovement).where(CashMovement.book_id == TR))).scalars().all()
        assert [(m.kind, m.amount, m.status) for m in opening] == [("reset_opening", pytest.approx(4000), "applied")]
        assert (await s.execute(select(ModeConfig).where(ModeConfig.book_id == TR))).first() is not None  # settings kept
        inv = await s.get(Book, INV)
        assert (await s.execute(select(BookPosition).where(BookPosition.book_id == INV))).first() is not None  # untouched
        assert inv.cash < 6000

    # Ids are never reused: the next fill of the reset book gets an id above every old one.
    new_order = await _order(sf, "tr-3", TR, conditions={"stop_price": 45_000})
    assert new_order > max_order
    await led.step()
    async with sf() as s:
        f = (await s.execute(select(PaperFill).where(PaperFill.book_id == TR))).scalars().one()
        assert f.id > max_fill
        b = await s.get(Book, TR)
        basis = sum(p.qty * p.avg_price for p in (await s.execute(
            select(BookPosition).where(BookPosition.book_id == TR))).scalars())
        assert b.cash + basis == pytest.approx(b.net_contributed + b.realized_pnl, abs=1e-6)


async def test_reset_waits_while_an_order_is_being_filled(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    claimed = await _order(sf, "tr-claimed", TR, status="claimed")
    cid = await _control(sf, TR, "reset")
    await led.step()
    async with sf() as s:
        assert (await s.get(BookControl, cid)).status == "pending"
        (await s.get(PaperOrder, claimed)).status = "rejected"
        await s.commit()
    await led.step()
    async with sf() as s:
        assert (await s.get(BookControl, cid)).status == "applied"


async def test_an_order_from_a_decision_made_before_the_reset_is_refused(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    async with sf() as s:
        d = Decision(event_key="ev:pre-reset", book_id=TR, symbol="BTC/USD", kind="trade_entry", status="final",
                     created_at=time.time())
        s.add(d)
        await s.commit()
        did = d.id
    cid = await _control(sf, TR, "reset")
    await led.step()
    async with sf() as s:
        dec = await s.get(Decision, did)
        assert dec.book_id == archive_id(cid, TR) and dec.event_key.startswith(archive_id(cid, TR) + "|")
    late = await _order(sf, "tr-late", TR, conditions={"stop_price": 45_000}, decision_id=did)
    await led.step()
    async with sf() as s:
        o = await s.get(PaperOrder, late)
        assert o.status == "rejected" and "before the portfolio was reset" in (o.status_reason or "")


async def test_remove_deletes_the_book_and_nothing_recreates_it(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    cid = await _control(sf, TR, "remove")
    await led.step()
    async with sf() as s:
        assert (await s.get(BookControl, cid)).status == "applied"
        assert await s.get(Book, TR) is None
        assert (await s.execute(select(ModeConfig).where(ModeConfig.book_id == TR))).first() is None
        assert (await s.execute(select(ModeConfig).where(ModeConfig.book_id == archive_id(cid, TR)))).first()
        await request_movement(s, "user:after-remove", TR, "contribution", 100.0, "user")
        await s.commit()
    order = await _order(sf, "tr-after", TR, conditions={"stop_price": 45_000})
    pause = await _control(sf, TR, "pause")
    await led.step()
    async with sf() as s:
        assert await s.get(Book, TR) is None
        assert (await s.get(PaperOrder, order)).status == "rejected"
        assert (await s.get(BookControl, pause)).status == "rejected"
        mv = (await s.execute(select(CashMovement).where(CashMovement.idempotency_key == "user:after-remove"))).scalar_one()
        assert mv.status == "rejected"
    # The same id can be set up again and starts empty, with settings back at version 1.
    await setup_books(sf, [{"book_id": TR, "capital": 1000, "config": trading_cfg(["BTC/USD"])}], setup_id="t2")
    await led.step()
    async with sf() as s:
        b = await s.get(Book, TR)
        assert b is not None and b.cash == pytest.approx(1000)
        versions = [r.version for r in (await s.execute(select(ModeConfig).where(ModeConfig.book_id == TR))).scalars()]
        assert versions == [1]


async def test_reset_of_a_missing_book_is_refused_and_creates_nothing(cfg, sf, clock):
    await setup_books(sf, [{"book_id": INV, "capital": 1000, "config": investing_cfg({"BTC/USD": 1.0})}])
    led = ledger(cfg, sf, clock)
    await led.step()
    cid = await _control(sf, TR, "reset")
    await led.step()
    async with sf() as s:
        ctl = await s.get(BookControl, cid)
        assert ctl.status == "rejected" and await s.get(Book, TR) is None


def test_fund_brake_level_is_kept_through_a_reset() -> None:
    import asyncio

    class _S:
        def __init__(self, fs: FundState) -> None:
            self.fs = fs

        async def get(self, _model: Any, _key: Any) -> FundState:
            return self.fs

    for gain in (1.2, 0.8):  # a book at +20% or -20% of the market's money
        fs = FundState(market="crypto", peak_nav=12_000.0, last_net_contributed=10_000.0)
        nav_before = 10_000.0 * gain
        drawdown_before = nav_before / fs.peak_nav
        nav_after = nav_before - 4_000.0 * gain + 4_000.0  # the reset book drops back to the money put in
        asyncio.run(_rebase_fund(_S(fs), "crypto", nav_before, nav_after, 10_000.0))  # type: ignore[arg-type]
        assert nav_after / fs.peak_nav == pytest.approx(drawdown_before)
        assert fs.last_net_contributed == 10_000.0


# ---------------------------------------------------------------- API
def _app(cfg: Any, sf: Any) -> Any:
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                       budget_summary=Budget(cfg.desk, sf).summary))


async def test_api_needs_the_typed_word_and_allows_one_pending_reset(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://testserver") as c:
        url = f"/api/v2/books/{TR}/control"
        assert (await c.post(url, json={"action": "reset", "confirm": "RESET"})).status_code == 403  # no CSRF header
        assert (await c.post(url, headers=H, json={"action": "reset"})).status_code == 422
        assert (await c.post(url, headers=H, json={"action": "reset", "confirm": "reset"})).status_code == 422
        assert (await c.post(url, headers=H, json={"action": "remove", "confirm": "RESET"})).status_code == 422
        assert (await c.post(url, headers=H, json={"action": "reset", "confirm": "RESET", "flatten": True})).status_code == 422
        assert (await c.post("/api/v2/books/trading:us/control", headers=H,
                             json={"action": "reset", "confirm": "RESET"})).status_code == 404
        assert (await c.post("/api/v2/books/lab:crypto/control", headers=H,
                             json={"action": "reset", "confirm": "RESET"})).status_code == 404
        ok = await c.post(url, headers=H, json={"action": "reset", "confirm": "RESET"})
        assert ok.status_code == 200, ok.text
        busy = await c.post(url, headers=H, json={"action": "remove", "confirm": "REMOVE"})
        assert busy.status_code == 409
        view = (await c.get(f"/api/v2/books/{TR}")).json()
        assert view["reset_control"]["status"] == "pending"
        paths = ("/api/v2/overview", f"/api/v2/books/{TR}", "/api/v2/activity", "/api/v2/markets/crypto",
                 "/api/v2/decisions", "/api/v2/chart/BTC/USD", "/api/v2/fund", "/api/v2/goal")
        before = {p: await c.get(p) for p in paths}
        await led.step()
        after = {p: await c.get(p) for p in paths}
        for p, r in after.items():
            assert r.status_code == 200, (p, r.text[:200])
            assert '"~' not in r.text, p
        view = after[f"/api/v2/books/{TR}"].json()
        assert view["reset_control"]["status"] == "applied" and view["positions"] == []
        # The reset book's trades really left the cross-book lists (not just renamed).
        fills = lambda r: [x for x in r.json()["recent_fills"] if x.get("book_id") == TR]  # noqa: E731
        assert fills(before["/api/v2/overview"]) and not fills(after["/api/v2/overview"])
        act = after["/api/v2/activity"].json()
        items = act["items"] if isinstance(act, dict) else act
        assert not [e for e in items if e.get("book_id") == TR and e.get("type") == "fill"]
        assert "~" not in after["/api/v2/activity"].text


async def test_a_removed_book_can_be_added_again_through_the_api(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://testserver") as c:
        r = await c.post(f"/api/v2/books/{TR}/control", headers=H, json={"action": "remove", "confirm": "REMOVE"})
        assert r.status_code == 200
        await led.step()
        assert (await c.get(f"/api/v2/books/{TR}")).status_code == 404
        add = await c.post("/api/v2/books", headers=H, json={
            "mode": "trading", "market": "crypto", "capital": 1500,
            "config": {"timeframe": "1h", "symbols": ["BTC/USD"], "max_daily_loss_pct": 0.02,
                       "max_order_notional": 1000}})
        assert add.status_code == 200, add.text
        await led.step()
        view = (await c.get(f"/api/v2/books/{TR}")).json()
    assert view["cash"] == pytest.approx(1500) and view["positions"] == [] and view["config_version"] == 1


# ---------------------------------------------------------------- paper Sell all
async def _held(sf: Any, book: str) -> float:
    async with sf() as s:
        return float(sum(p.qty for p in (await s.execute(
            select(BookPosition).where(BookPosition.book_id == book))).scalars()))


async def test_sell_all_on_an_investing_book_sells_and_pauses_it(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    assert await _held(sf, INV) > 0
    async with sf() as s:
        await request_control(s, INV, "pause", "user", flatten=True)
        await s.commit()
    await led.step()
    await led.step()
    async with sf() as s:
        b = await s.get(Book, INV)
        sells = list((await s.execute(select(PaperOrder).where(PaperOrder.book_id == INV,
                                                               PaperOrder.purpose == "exit_flatten"))).scalars())
    assert b.status == "paused" and sells and all(o.status == "filled" for o in sells), [o.status_reason for o in sells]
    assert await _held(sf, INV) == 0


async def test_sell_all_on_a_disabled_book_keeps_it_disabled(cfg, sf, clock):
    led = await _two_books_with_trades(cfg, sf, clock)
    await _control(sf, INV, "disable")
    await led.step()
    async with sf() as s:
        await request_control(s, INV, "disable", "user", flatten=True)
        await s.commit()
    await led.step()
    await led.step()
    async with sf() as s:
        assert (await s.get(Book, INV)).status == "disabled"
    assert await _held(sf, INV) == 0


# ---------------------------------------------------------------- Lab sleeve
async def test_reset_of_a_trading_book_folds_its_lab_money_back(cfg, sf, clock):
    from trading_ai.core.models import LabPosition

    led = await _two_books_with_trades(cfg, sf, clock)
    async with sf() as s:
        s.add(Book(id="lab:crypto", mode="trading", market="crypto", currency="USD", status="active", cash=450.0,
                   net_contributed=500.0, realized_pnl=-50.0, fees_paid=1.0, peak_equity=500.0, day="",
                   day_start_equity=500.0, day_start_contributed=500.0, created_at=clock(), updated_at=clock()))
        s.add(LabPosition(book_id="lab:crypto", symbol="ETH/USD", updated_at=clock()))
        await s.commit()
    cid = await _control(sf, TR, "reset")
    await led.step()
    async with sf() as s:
        ctl = await s.get(BookControl, cid)
        assert ctl.status == "applied", ctl.effects
        assert await s.get(Book, "lab:crypto") is None
        assert (await s.execute(select(LabPosition))).first() is None
        b = await s.get(Book, TR)
        assert b.cash == b.net_contributed == pytest.approx(4500)
        assert "lab:crypto" in ctl.effects["archive"]


# ---------------------------------------------------------------- real-money executor
async def test_a_paper_reset_never_halts_or_sells_real_money(sf: Any, tmp_path: Path) -> None:
    from tests import test_live as tl

    async with sf() as s:  # a reset applied before the executor started is never acted on
        s.add(BookControl(book_id=tl.SRC, action="reset", requested_at=tl.T0 - 10, requested_by="user",
                          status="applied", applied_at=tl.T0 - 5))
        await s.commit()
    ex = await tl.started(sf, tmp_path, tl.Clock())
    await tl.fill(sf)
    await ex.step()
    held = ex.journal.positions(tl.BOOK)
    assert held and not ex.journal.halts_for(tl.BOOK) and not ex.journal.kept(tl.BOOK)

    # The paper book is reset by hand: its holdings vanish without a sale, and the control is applied.
    await tl.flat_paper(sf)
    async with sf() as s:
        s.add(BookControl(book_id=tl.SRC, action="reset", requested_at=tl.T0, requested_by="user",
                          status="applied", applied_at=tl.T0))
        await s.commit()
    n = len(tl.proposals(ex))
    await ex.step()
    assert len(tl.proposals(ex)) == n  # no level-check sell
    assert ex.journal.positions(tl.BOOK) == held
    assert not ex.journal.halts_for(tl.BOOK)  # real money is separate: not halted either
    assert set(ex.journal.kept(tl.BOOK)) == set(held)
    await ex.step()
    assert len(tl.proposals(ex)) == n


async def test_executor_never_skips_a_reset_that_was_applied_late(sf: Any, tmp_path: Path) -> None:
    """Controls are not applied in id order: a reset waiting on an order being filled is applied after a later one."""
    from tests import test_live as tl

    ex = await tl.started(sf, tmp_path, tl.Clock())
    await tl.fill(sf)
    await ex.step()
    async with sf() as s:
        waiting = BookControl(book_id=tl.SRC, action="reset", requested_at=tl.T0, requested_by="user", status="pending")
        later = BookControl(book_id=INV, action="reset", requested_at=tl.T0, requested_by="user", status="applied",
                            applied_at=tl.T0)
        s.add_all([waiting, later])
        await s.commit()
        wid = waiting.id
    await ex.step()
    assert not ex.journal.kept(tl.BOOK)
    await tl.flat_paper(sf)
    async with sf() as s:
        w = await s.get(BookControl, wid)
        w.status, w.applied_at = "applied", tl.T0 + 1
        await s.commit()
    n = len(tl.proposals(ex))
    await ex.step()
    assert len(tl.proposals(ex)) == n  # the late reset was seen: nothing sold
    assert ex.journal.kept(tl.BOOK) and not ex.journal.halts_for(tl.BOOK)

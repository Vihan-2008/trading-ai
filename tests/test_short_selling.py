"""Paper short selling on v2 trading books: switched per market, capped, protected, charged, exactly once."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from tests.v2_helpers import Clock, investing_cfg, ledger, set_crypto, setup_books, trading_cfg
from trading_ai.core.models import (
    Book,
    BookPosition,
    BorrowCharge,
    CashMovement,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.core.ops import KILL_SWITCH, set_state
from trading_ai.modes.requests import request_control, request_movement
from trading_ai.risk.ledger_service import LedgerService
from trading_ai.risk.limits import MarketLimits, ShortLimits

SYM = "BTC/USD"
BOOK = "trading:crypto"


def _shorting(led: LedgerService, **kw: float) -> LedgerService:
    """The same ledger with paper shorts switched on for crypto (the shipped files leave them off)."""
    m = led.limits.market("crypto")
    short = ShortLimits(enabled=True, borrow_bps_per_year=kw.pop("borrow", 4380.0), **kw)
    markets = dict(led.limits.markets) | {"crypto": MarketLimits(**(m.model_dump() | {"short": short}))}
    led.limits = led.limits.model_copy(update={"markets": markets})
    return led


async def _order(sf, key, side, *, book=BOOK, notional=None, qty=None, purpose="entry_short", reduce_only=False,
                 conditions=None, created_at=None) -> int:
    async with sf() as s:
        o = PaperOrder(idempotency_key=key, book_id=book, symbol=SYM, side=side, purpose=purpose, notional=notional,
                       qty=qty, reduce_only=reduce_only, status="pending", created_by="test",
                       created_at=created_at or 0.0, conditions=conditions or {})
        s.add(o)
        await s.commit()
        return o.id


async def _get(sf, model, key):
    async with sf() as s:
        return await s.get(model, key)


async def _status(sf, oid) -> tuple[str, str | None]:
    o = await _get(sf, PaperOrder, oid)
    return o.status, o.status_reason


async def _identity_gap(sf, bid=BOOK) -> float:
    async with sf() as s:
        b = await s.get(Book, bid)
        basis = sum(p.qty * p.avg_price for p in (await s.execute(
            select(BookPosition).where(BookPosition.book_id == bid))).scalars())
    return b.cash + basis - (b.net_contributed + b.realized_pnl)


async def _qty(sf, bid=BOOK) -> float:
    p = await _get(sf, BookPosition, (bid, SYM))
    return p.qty if p else 0.0


@pytest.fixture
def clock() -> Clock:
    return Clock()


async def _start(cfg, sf, clock, *, shorts=True, book_cfg=None, **kw):
    await setup_books(sf, [
        {"book_id": "investing:crypto", "capital": 5000, "config": investing_cfg({SYM: 1.0})},
        {"book_id": BOOK, "capital": 10_000, "config": book_cfg or trading_cfg([SYM])},
    ])
    await set_crypto(sf, SYM, 50_000, clock())
    led = ledger(cfg, sf, clock)
    if shorts:
        _shorting(led, **kw)
    await led.step()
    return led


async def test_shipped_limits_keep_shorts_off(cfg, sf, clock):
    led = await _start(cfg, sf, clock, shorts=False)
    oid = await _order(sf, "s1", "sell", notional=500, created_at=clock())
    await led.step()
    status, why = await _status(sf, oid)
    assert status == "rejected" and "not switched on" in (why or "")
    assert await _qty(sf) == 0.0


async def test_short_open_stop_on_rising_price_and_identity(cfg, sf, clock):
    led = await _start(cfg, sf, clock)
    oid = await _order(sf, "s1", "sell", notional=800, created_at=clock(),
                       conditions={"stop_price": 51_000, "target_price": 47_000, "max_hold_hours": 24})
    await led.step()
    assert (await _status(sf, oid))[0] == "filled"
    q = await _qty(sf)
    assert q < 0
    async with sf() as s:
        fill = (await s.execute(select(PaperFill).where(PaperFill.order_id == oid))).scalars().one()
        prot = {p.kind: p.trigger_price for p in (await s.execute(select(ProtectiveOrder))).scalars()}
    assert fill.side == "sell" and fill.effect == "open" and fill.price < 50_000  # sold at the bid
    assert prot["stop"] == 51_000 and prot["target"] == 47_000  # stop above, target below
    assert await _identity_gap(sf) == pytest.approx(0, abs=1e-6)
    book = await _get(sf, Book, BOOK)
    assert book.cash > 10_000  # proceeds received ...
    clock.advance(60)
    await set_crypto(sf, SYM, 49_800, clock())  # falling: the short is fine, nothing fires
    await led.step()
    assert await _qty(sf) == pytest.approx(q)
    clock.advance(60)
    await set_crypto(sf, SYM, 51_200, clock())  # rising through the stop
    await led.step()
    assert await _qty(sf) == 0.0
    async with sf() as s:
        cover = (await s.execute(select(PaperFill).where(PaperFill.book_id == BOOK, PaperFill.side == "buy"))
                 ).scalars().one()
        po = {p.kind: p.status for p in (await s.execute(select(ProtectiveOrder))).scalars()}
    assert cover.effect == "close" and cover.realized_pnl < 0
    assert po == {"stop": "done", "target": "cancelled", "time": "cancelled"}
    assert await _identity_gap(sf) == pytest.approx(0, abs=1e-6)
    assert (await _get(sf, Book, BOOK)).cash < 10_000  # ... but a losing short costs money


async def test_short_target_fires_on_falling_price(cfg, sf, clock):
    led = await _start(cfg, sf, clock)
    await _order(sf, "s1", "sell", notional=800, created_at=clock(), conditions={"target_price": 48_000})
    await led.step()
    clock.advance(60)
    await set_crypto(sf, SYM, 47_900, clock())
    await led.step()
    assert await _qty(sf) == 0.0
    async with sf() as s:
        cover = (await s.execute(select(PaperFill).where(PaperFill.side == "buy", PaperFill.book_id == BOOK))
                 ).scalars().one()
    assert cover.realized_pnl > 0
    # the hard stop (stop_loss_pct above entry) was set even without a plan stop
    async with sf() as s:
        stop = (await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.kind == "stop"))).scalars().one()
    assert stop.trigger_price == pytest.approx(50_000 * (1 + led.limits.stop_loss_pct), rel=1e-3)


async def test_short_caps_resize_and_proceeds_are_not_buying_power(cfg, sf, clock):
    led = await _start(cfg, sf, clock, max_short_position_pct=0.05, max_short_exposure_pct=0.10)
    oid = await _order(sf, "s1", "sell", notional=2000, created_at=clock())
    await led.step()
    o = await _get(sf, PaperOrder, oid)
    assert o.status == "filled" and "max_short_position_pct" in (o.status_reason or "")
    async with sf() as s:
        fill = (await s.execute(select(PaperFill).where(PaperFill.order_id == oid))).scalars().one()
    assert fill.notional <= 0.05 * 10_000 * 1.01
    # the short sale's proceeds cannot be withdrawn
    async with sf() as s:
        await request_movement(s, "w1", BOOK, "withdrawal", -10_200, "test")
        await s.commit()
    await led.step()
    async with sf() as s:
        mv = (await s.execute(select(CashMovement).where(CashMovement.idempotency_key == "w1"))).scalars().one()
    assert mv.status == "rejected" and "owed back" in (mv.reason or "")


async def test_one_direction_per_symbol_and_book_settings(cfg, sf, clock):
    led = await _start(cfg, sf, clock)
    await _order(sf, "s1", "sell", notional=500, created_at=clock())
    await led.step()
    buy = await _order(sf, "b1", "buy", notional=500, purpose="entry", created_at=clock())
    await led.step()
    assert "short position in this symbol is open" in ((await _status(sf, buy))[1] or "")
    # investing books never sell short (refused before any check)
    inv = await _order(sf, "i1", "sell", book="investing:crypto", notional=500, created_at=clock())
    await led.step()
    assert (await _status(sf, inv)) == ("rejected", "investing books never sell short")
    # a reduce-only buy not created by the ledger is refused
    fake = await _order(sf, "x1", "buy", qty=0.001, purpose="exit_stop", reduce_only=True, created_at=clock())
    await led.step()
    assert "not created by the ledger" in ((await _status(sf, fake))[1] or "")


async def test_book_setting_off_refuses_shorts(cfg, sf, clock):
    led = await _start(cfg, sf, clock, book_cfg=trading_cfg([SYM], short_selling="off"))
    oid = await _order(sf, "s1", "sell", notional=500, created_at=clock())
    await led.step()
    assert "switched off in this book's settings" in ((await _status(sf, oid))[1] or "")


async def test_no_short_while_long_open(cfg, sf, clock):
    led = await _start(cfg, sf, clock)
    await _order(sf, "b1", "buy", notional=500, purpose="entry", created_at=clock())
    await led.step()
    oid = await _order(sf, "s1", "sell", notional=500, created_at=clock())
    await led.step()
    assert "long position in this symbol is open" in ((await _status(sf, oid))[1] or "")
    assert await _qty(sf) > 0


async def test_cover_fills_with_kill_switch_and_flatten_covers(cfg, sf, clock):
    led = await _start(cfg, sf, clock)
    await _order(sf, "s1", "sell", notional=800, created_at=clock(), conditions={"stop_price": 51_000})
    await led.step()
    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": True}, "test")
        await s.commit()
    clock.advance(60)
    await set_crypto(sf, SYM, 51_500, clock())
    await led.step()
    assert await _qty(sf) == 0.0  # the stop's buy-back filled despite the kill switch
    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": False}, "test")
        await s.commit()
    await _order(sf, "s2", "sell", notional=800, created_at=clock())
    await led.step()
    assert await _qty(sf) < 0
    async with sf() as s:
        await request_control(s, BOOK, "pause", "test", flatten=True)
        await s.commit()
    await led.step()
    await led.step()
    assert await _qty(sf) == 0.0
    assert await _identity_gap(sf) == pytest.approx(0, abs=1e-6)


async def test_borrow_is_charged_once_per_period(cfg, sf, clock):
    led = await _start(cfg, sf, clock, borrow=8760.0)  # 87.6% a year = 0.01% an hour, easy to check
    await _order(sf, "s1", "sell", notional=1000, created_at=clock())
    await led.step()
    q = -(await _qty(sf))
    cash0 = (await _get(sf, Book, BOOK)).cash
    clock.advance(3 * 3600 + 120)
    await set_crypto(sf, SYM, 50_000, clock())
    await led.step()
    await led.step()  # same hour: nothing more
    async with sf() as s:
        rows = list((await s.execute(select(BorrowCharge))).scalars())
    assert len(rows) == 1
    hours = (rows[0].period_end - rows[0].period_start) / 3600
    assert 2.9 < hours <= 3.1
    assert rows[0].amount == pytest.approx(q * 50_000 * 0.0001 * hours, rel=1e-3)
    assert (await _get(sf, Book, BOOK)).cash == pytest.approx(cash0 - rows[0].amount)
    assert await _identity_gap(sf) == pytest.approx(0, abs=1e-6)
    clock.advance(3600)
    await set_crypto(sf, SYM, 50_000, clock())
    await led.step()
    async with sf() as s:
        assert (await s.execute(select(func.count(BorrowCharge.id)))).scalar() == 2


async def test_short_entry_fills_exactly_once(cfg, sf, clock):
    led = await _start(cfg, sf, clock)
    oid = await _order(sf, "s1", "sell", notional=500, created_at=clock())
    assert await led.process_one(oid) is True
    assert await led.process_one(oid) is False
    async with sf() as s:
        assert (await s.execute(select(func.count(PaperFill.id)).where(PaperFill.order_id == oid))).scalar() == 1


async def test_book_api_reports_the_short_side_and_what_is_owed(cfg, sf, clock):
    import httpx

    from trading_ai.api.app import create_app
    from trading_ai.api.v2 import V2Context
    from trading_ai.desk.budget import Budget

    led = await _start(cfg, sf, clock, borrow=8760.0)
    await _order(sf, "s1", "sell", notional=1000, created_at=clock(), conditions={"stop_price": 52_000})
    await led.step()
    clock.advance(2 * 3600 + 60)
    await set_crypto(sf, SYM, 49_000, clock())
    await led.step()
    app = create_app(sf, v2=V2Context(cfg=cfg, limits=led.limits, limits_hash="t",
                                      budget_summary=Budget(cfg.desk, sf).summary))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        b = (await c.get(f"/api/v2/books/{BOOK}")).json()
    pos = b["positions"][0]
    assert pos["side"] == "short" and pos["qty"] < 0 and pos["value"] < 0
    assert pos["unrealized"] > 0 and pos["unrealized_pct"] > 0  # the price fell: the short is making money
    sh = b["shorts"]
    assert sh["market_enabled"] and sh["active"] and sh["book_setting"] == "auto"
    assert sh["short_value"] == pytest.approx(-pos["value"])
    assert sh["borrow_paid"] > 0
    assert 0 <= sh["buying_power"] < b["cash"]  # the sale's proceeds are not spendable
    assert {f["effect"] for f in b["fills"]} == {"open"}

"""v2 ledger: books per (mode, market), exactly-once fills, protective exits, isolation, FX, legacy."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from tests.v2_helpers import (
    T0,
    Clock,
    investing_cfg,
    ledger,
    set_crypto,
    set_fx,
    set_quote,
    setup_books,
    trading_cfg,
)
from trading_ai.core.models import (
    Book,
    BookPosition,
    CashMovement,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.modes.requests import request_control, request_transfer


async def _order(sf, key, book, sym, side, *, notional=None, qty=None, reduce_only=False, purpose="entry",
                 created_at=T0, conditions=None, expires_at=None) -> int:
    async with sf() as s:
        o = PaperOrder(idempotency_key=key, book_id=book, symbol=sym, side=side, purpose=purpose,
                       notional=notional, qty=qty, reduce_only=reduce_only, status="pending",
                       created_by="test", created_at=created_at, conditions=conditions or {},
                       expires_at=expires_at)
        s.add(o)
        await s.commit()
        return o.id


async def _book(sf, bid) -> Book:
    async with sf() as s:
        b = await s.get(Book, bid)
        assert b is not None
        return b


async def _pos(sf, bid, sym) -> float:
    async with sf() as s:
        p = await s.get(BookPosition, (bid, sym))
        return p.qty if p else 0.0


async def _fills(sf, **where) -> int:
    async with sf() as s:
        q = select(func.count(PaperFill.id))
        for k, v in where.items():
            q = q.where(getattr(PaperFill, k) == v)
        return int((await s.execute(q)).scalar() or 0)


@pytest.fixture
def clock() -> Clock:
    return Clock()


async def test_setup_allocates_capital_and_enables_books(cfg, sf, clock):
    await setup_books(sf, [
        {"book_id": "investing:crypto", "capital": 6000, "config": investing_cfg({"BTC/USD": 1.0})},
        {"book_id": "trading:crypto", "capital": 4000, "config": trading_cfg(["BTC/USD"])},
    ])
    led = ledger(cfg, sf, clock)
    await led.step()
    await led.step()  # idempotent: a second pass changes nothing
    inv, tr = await _book(sf, "investing:crypto"), await _book(sf, "trading:crypto")
    assert (inv.cash, inv.net_contributed, inv.status) == (6000, 6000, "active")
    assert (tr.cash, tr.net_contributed) == (4000, 4000)


async def test_trading_entry_stop_exit_leaves_investing_units_and_reconciles(cfg, sf, clock):
    await setup_books(sf, [
        {"book_id": "investing:crypto", "capital": 6000, "config": investing_cfg({"BTC/USD": 1.0})},
        {"book_id": "trading:crypto", "capital": 4000, "config": trading_cfg(["BTC/USD"])},
    ])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "inv-1", "investing:crypto", "BTC/USD", "buy", notional=3000, purpose="scheduled_buy")
    await _order(sf, "tr-1", "trading:crypto", "BTC/USD", "buy", notional=1000,
                 conditions={"stop_price": 48_000, "target_price": 54_000, "max_hold_hours": 48})
    await led.step()
    inv_qty, tr_qty = await _pos(sf, "investing:crypto", "BTC/USD"), await _pos(sf, "trading:crypto", "BTC/USD")
    assert inv_qty > 0 and tr_qty > 0
    async with sf() as s:
        kinds = sorted(r.kind for r in (await s.execute(select(ProtectiveOrder))).scalars())
    assert kinds == ["stop", "target", "time"]

    clock.advance(60)
    await set_crypto(sf, "BTC/USD", 47_500, clock())  # crosses the stop
    await led.step()  # trigger -> exit order -> fill in the same step
    assert await _pos(sf, "trading:crypto", "BTC/USD") == 0.0
    assert await _pos(sf, "investing:crypto", "BTC/USD") == pytest.approx(inv_qty)  # untouched
    async with sf() as s:
        exit_fill = (await s.execute(select(PaperFill).where(PaperFill.book_id == "trading:crypto",
                                                             PaperFill.side == "sell"))).scalars().one()
        po = {r.kind: r.status for r in (await s.execute(select(ProtectiveOrder))).scalars()}
    assert exit_fill.price < 47_500 * 1.0  # filled at the observed bid, below the trigger
    assert po["stop"] == "done" and po["target"] == "cancelled" and po["time"] == "cancelled"

    # Per-book identity: cash + cost basis == contributed + realized (fees folded in)
    for bid in ("investing:crypto", "trading:crypto"):
        b = await _book(sf, bid)
        async with sf() as s:
            basis = sum(p.qty * p.avg_price for p in (await s.execute(
                select(BookPosition).where(BookPosition.book_id == bid))).scalars())
        assert b.cash + basis == pytest.approx(b.net_contributed + b.realized_pnl, abs=1e-6)
    tr = await _book(sf, "trading:crypto")
    assert tr.realized_pnl < 0 and tr.fees_paid > 0
    # Combined: equity sums exactly; contributed sums to the 10,000 allocated (no double count)
    inv, trb = await _book(sf, "investing:crypto"), tr
    assert inv.net_contributed + trb.net_contributed == pytest.approx(10_000)


async def test_concurrent_workers_fill_once(cfg, sf, clock):
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 5000,
                            "config": investing_cfg({"BTC/USD": 1.0})}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    a, b = ledger(cfg, sf, clock, worker_id="a"), ledger(cfg, sf, clock, worker_id="b")
    await a.step()
    oid = await _order(sf, "dup-1", "investing:crypto", "BTC/USD", "buy", notional=1000)
    results = await asyncio.gather(a.process_one(oid), b.process_one(oid), a.process_one(oid))
    assert sum(results) == 1
    assert await _fills(sf, order_id=oid) == 1
    assert (await _book(sf, "investing:crypto")).cash == pytest.approx(5000 - 1000 * 1.008, rel=2e-3)


async def test_crash_mid_fill_rolls_back_then_fills_exactly_once(cfg, sf, clock):
    await setup_books(sf, [{"book_id": "investing:crypto", "capital": 5000,
                            "config": investing_cfg({"BTC/USD": 1.0})}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())

    def boom(point: str) -> None:
        if point == "after_fill_flush":
            raise RuntimeError("simulated worker crash")

    crashing = ledger(cfg, sf, clock, fault=boom)
    await crashing.step()  # applies setup
    oid = await _order(sf, "crash-1", "investing:crypto", "BTC/USD", "buy", notional=1000)
    assert await crashing.process_one(oid) is False
    assert await _fills(sf) == 0
    assert (await _book(sf, "investing:crypto")).cash == 5000  # nothing leaked
    async with sf() as s:
        assert (await s.get(PaperOrder, oid)).status == "pending"
    healthy = ledger(cfg, sf, clock)
    assert await healthy.process_one(oid) is True
    assert await healthy.process_one(oid) is False
    assert await _fills(sf) == 1


async def test_stale_price_defers_exit_then_fills_at_first_fresh_price(cfg, sf, clock):
    """The stop is crossed while the feed is silent: nothing is invented. When prices return, the exit
    triggers and fills at the first FRESH observed price (worse than the stop here), recorded as such."""
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 4000, "config": trading_cfg(["BTC/USD"])}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "e1", "trading:crypto", "BTC/USD", "buy", notional=1000, conditions={"stop_price": 49_000})
    await led.step()
    clock.advance(600)  # data feed silent for 10 minutes: the last price is stale
    await led.step()
    async with sf() as s:
        assert (await s.execute(select(PaperFill).where(PaperFill.side == "sell"))).first() is None
        stop = (await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.kind == "stop"))).scalars().one()
        assert stop.status == "active"  # cannot trigger on a stale price
    await set_crypto(sf, "BTC/USD", 48_000, clock())  # feed resumes below the stop
    await led.step()
    async with sf() as s:
        f = (await s.execute(select(PaperFill).where(PaperFill.side == "sell"))).scalars().one()
        stop = await s.get(ProtectiveOrder, stop.id)
    assert f.price < 48_000 and f.quote_ts == clock()  # the price that was actually observed
    assert stop.observed_price == pytest.approx(48_000, rel=1e-3)


async def test_forged_order_rows_are_rejected_by_the_ledger(cfg, sf, clock):
    """Security review finding 1 (reproduced: a reduce-only 'exit' with qty=-1000 filled as a $200k buy).
    The ledger now re-validates every row, whoever wrote it."""
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 4000, "config": trading_cfg(["BTC/USD"])},
                           {"book_id": "investing:crypto", "capital": 4000, "config": investing_cfg({"BTC/USD": 1.0})}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "inv", "investing:crypto", "BTC/USD", "buy", notional=1000)
    await led.step()
    bad = [
        await _order(sf, "neg", "trading:crypto", "BTC/USD", "sell", qty=-1000, reduce_only=True, purpose="exit_stop"),
        await _order(sf, "steal", "investing:crypto", "BTC/USD", "sell", reduce_only=True, purpose="exit_stop"),
        await _order(sf, "xmkt", "trading:crypto", "US:AAPL", "buy", notional=100),
        await _order(sf, "notlisted", "trading:crypto", "ETH/USD", "buy", notional=100),
        await _order(sf, "inf", "trading:crypto", "BTC/USD", "buy", notional=float("inf")),
    ]
    inv_qty = await _pos(sf, "investing:crypto", "BTC/USD")
    await led.step()
    async with sf() as s:
        st = {o.idempotency_key: (o.status, o.status_reason) for o in (await s.execute(
            select(PaperOrder).where(PaperOrder.id.in_(bad)))).scalars()}
    assert all(v[0] == "rejected" for v in st.values()), st
    assert await _pos(sf, "investing:crypto", "BTC/USD") == pytest.approx(inv_qty)
    assert (await _book(sf, "trading:crypto")).cash == pytest.approx(4000)


async def test_pause_cancels_pending_entries_keeps_exits_other_book_runs(cfg, sf, clock):
    await setup_books(sf, [
        {"book_id": "investing:crypto", "capital": 5000, "config": investing_cfg({"BTC/USD": 1.0})},
        {"book_id": "trading:crypto", "capital": 5000, "config": trading_cfg(["BTC/USD"])},
    ])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "t-in", "trading:crypto", "BTC/USD", "buy", notional=1000, conditions={"stop_price": 45_000})
    await led.step()
    pending_entry = await _order(sf, "t-in2", "trading:crypto", "BTC/USD", "buy", notional=500,
                                 conditions={"max_price": 1.0})  # deferred: price above max
    await led.step()
    async with sf() as s:
        await request_control(s, "trading:crypto", "pause", "test")
        await s.commit()
    await led.step()
    async with sf() as s:
        assert (await s.get(PaperOrder, pending_entry)).status == "cancelled"
        stops = (await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.status == "active"))).scalars().all()
    assert len(stops) == 1  # protective stop still armed while paused
    assert (await _book(sf, "trading:crypto")).status == "paused"
    blocked = await _order(sf, "t-in3", "trading:crypto", "BTC/USD", "buy", notional=300)
    inv = await _order(sf, "i-1", "investing:crypto", "BTC/USD", "buy", notional=300)
    await led.step()
    async with sf() as s:
        assert (await s.get(PaperOrder, blocked)).status == "rejected"
        assert (await s.get(PaperOrder, inv)).status == "filled"  # investing keeps running


async def test_nse_order_fills_at_next_session_official_close_with_inr_charges(cfg, sf, clock):
    await setup_books(sf, [{"book_id": "investing:in", "capital": 200_000,
                            "config": investing_cfg({"NSE:INFY": 1.0}, max_order_notional=100_000)}])
    await set_quote(sf, "NSE:INFY", "in", 1500.0, clock(), kind="official_close", session_date="2026-11-12",
                    lot=1.0, daily_value=5e9)
    led = ledger(cfg, sf, clock)
    await led.step()
    oid = await _order(sf, "in-1", "investing:in", "NSE:INFY", "buy", notional=30_000, purpose="scheduled_buy")
    await led.step()
    async with sf() as s:
        o = await s.get(PaperOrder, oid)
        assert o.status == "pending" and "2026-11-13 session" in o.status_reason
    clock.advance(6 * 3600)  # after the 13 Nov close (15:30 IST); bhavcopy published
    await set_quote(sf, "NSE:INFY", "in", 1520.0, clock(), kind="official_close", session_date="2026-11-13",
                    lot=1.0, daily_value=5e9)
    await led.step()
    async with sf() as s:
        f = (await s.execute(select(PaperFill).where(PaperFill.order_id == oid))).scalars().one()
    assert f.qty == 19.0  # whole shares only
    assert f.price == pytest.approx(1520 * 1.0005)
    assert f.price_source == "nse_official_close:2026-11-13"
    assert f.fee_detail["stt"] == pytest.approx(f.notional * 0.001, rel=1e-3)
    assert f.fee_detail["stamp_duty"] > 0


async def test_cross_currency_transfer_uses_reference_rate_and_records_it(cfg, sf, clock):
    await setup_books(sf, [
        {"book_id": "investing:us", "capital": 10_000, "config": investing_cfg({"US:VTI": 1.0})},
        {"book_id": "investing:in", "capital": 0, "config": investing_cfg({"NSE:INFY": 1.0})},
    ])
    await set_fx(sf, 88.0)
    led = ledger(cfg, sf, clock)
    await led.step()
    async with sf() as s:
        await request_transfer(s, "fx-1", "investing:us", "investing:in", 1000, "test", fx_spread_bps=25)
        await request_transfer(s, "fx-1", "investing:us", "investing:in", 1000, "test", fx_spread_bps=25)
        await s.commit()
    await led.step()
    us, inr = await _book(sf, "investing:us"), await _book(sf, "investing:in")
    assert us.cash == 9000 and us.net_contributed == 9000  # applied once despite the retry
    assert inr.cash == pytest.approx(1000 * 88 * (1 - 0.0025))
    async with sf() as s:
        leg = (await s.execute(select(CashMovement).where(CashMovement.kind == "transfer_in"))).scalars().one()
    assert leg.fx["reference"] == 88.0 and leg.fx["source"] == "fixture"


async def test_trading_buy_rejected_on_eod_only_market(cfg, sf, clock):
    await setup_books(sf, [{"book_id": "trading:in", "capital": 100_000, "config": trading_cfg(["NSE:INFY"])}])
    await set_quote(sf, "NSE:INFY", "in", 1500.0, clock(), kind="official_close", session_date="2026-11-14",
                    lot=1.0, daily_value=5e9)
    led = ledger(cfg, sf, clock)
    await led.step()
    oid = await _order(sf, "tin", "trading:in", "NSE:INFY", "buy", notional=10_000)
    await led.step()
    async with sf() as s:
        o = await s.get(PaperOrder, oid)
    assert o.status == "rejected" and "trading not allowed" in o.status_reason


async def test_split_and_dividend_applied_once_identity_holds(cfg, sf, clock):
    from trading_ai.core.models import CorporateAction

    await setup_books(sf, [{"book_id": "investing:us", "capital": 10_000, "config": investing_cfg({"US:AAPL": 1.0})}])
    clock.t = 1_794_580_200.0  # 2026-11-13 14:30 UTC = 09:30 New York (EST, session open)
    await set_quote(sf, "US:AAPL", "us", 200.0, clock(), bid=199.9, ask=200.1)
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "aapl", "investing:us", "US:AAPL", "buy", notional=2000, created_at=clock())
    await led.step()
    qty0 = await _pos(sf, "investing:us", "US:AAPL")
    async with sf() as s:
        o = (await s.execute(select(PaperOrder))).scalars().one()
    assert qty0 > 0, (o.status, o.status_reason)
    async with sf() as s:
        s.add(CorporateAction(symbol="US:AAPL", ex_date="2026-11-16", kind="split", value=2.0, currency="USD",
                              source="fixture", detected_at=clock()))
        s.add(CorporateAction(symbol="US:AAPL", ex_date="2026-11-16", kind="dividend", value=0.25, currency="USD",
                              source="fixture", detected_at=clock()))
        await s.commit()
    await led.step()
    assert await _pos(sf, "investing:us", "US:AAPL") == qty0  # not yet ex-date
    clock.t = 1_794_830_400.0 + 3600  # Monday 2026-11-16, after midnight New York
    await led.step()
    await led.step()  # second pass applies nothing again
    qty1 = await _pos(sf, "investing:us", "US:AAPL")
    b = await _book(sf, "investing:us")
    async with sf() as s:
        p = await s.get(BookPosition, ("investing:us", "US:AAPL"))
    assert qty1 == pytest.approx(qty0 * 2)
    assert b.realized_pnl > 0  # dividend credited as income
    assert b.cash + p.qty * p.avg_price == pytest.approx(b.net_contributed + b.realized_pnl, abs=1e-6)


async def test_missing_instrument_data_defers_a_purchase_instead_of_rejecting_it(cfg, sf, clock):
    """Regression: a scheduled purchase placed before the stock feed had produced instrument data was
    rejected ('daily traded value 0 below floor'), silently skipping the user's purchase."""
    await setup_books(sf, [{"book_id": "investing:us", "capital": 5_000, "config": investing_cfg({"US:VTI": 1.0})}])
    clock.t = 1_794_580_200.0 + 600  # US session open
    led = ledger(cfg, sf, clock)
    await led.step()
    oid = await _order(sf, "vti-1", "investing:us", "US:VTI", "buy", notional=1000, purpose="scheduled_buy",
                       created_at=clock(), expires_at=clock() + 86400)
    await led.step()
    async with sf() as s:
        o = await s.get(PaperOrder, oid)
        assert o.status == "pending" and "waiting for instrument data" in o.status_reason
    clock.advance(30)
    await set_quote(sf, "US:VTI", "us", 300.0, clock(), bid=299.98, ask=300.02, daily_value=5e9)
    await led.step()
    async with sf() as s:
        assert (await s.get(PaperOrder, oid)).status == "filled"


async def test_daily_loss_limit_applies_on_a_books_first_day(cfg, sf, clock):
    """Regression: a book funded today kept day_start_equity = 0 until midnight, which disabled the daily
    loss limit for the whole first day."""
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 4000, "config": trading_cfg(["BTC/USD"])}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    b = await _book(sf, "trading:crypto")
    assert b.day_start_equity == pytest.approx(4000) and b.day_start_contributed == pytest.approx(4000)


async def test_pause_and_close_sells_a_long(cfg, sf, clock):
    """Regression: the close request's exit orders were refused (the book id's colon broke the key check)."""
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 4000, "config": trading_cfg(["BTC/USD"])}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    led = ledger(cfg, sf, clock)
    await led.step()
    await _order(sf, "tr-1", "trading:crypto", "BTC/USD", "buy", notional=1000)
    await led.step()
    assert await _pos(sf, "trading:crypto", "BTC/USD") > 0
    async with sf() as s:
        await request_control(s, "trading:crypto", "pause", "test", flatten=True)
        await s.commit()
    await led.step()
    await led.step()
    assert await _pos(sf, "trading:crypto", "BTC/USD") == 0.0

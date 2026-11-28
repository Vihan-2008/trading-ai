"""Paper pair trades of gate-confirmed Strategy Lab pairs findings in lab:crypto (shorts only there).

Both legs open in one ledger transaction or neither does, in the frozen hedge ratio; they close together; the desk's
trading book stays long-only; borrowing is charged to the finding; rollback stays possible."""

from __future__ import annotations

import subprocess
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import func, select

from tests.v2_helpers import ROOT, T0, Clock, ledger, set_crypto, setup_books, trading_cfg
from trading_ai.api.lab import _pairs_view
from trading_ai.core.db import upsert
from trading_ai.core.migrate import _v10_lab_pairs
from trading_ai.core.models import (
    Book,
    BookPosition,
    BorrowCharge,
    FundState,
    Heartbeat,
    LabFill,
    LabFinding,
    LabMark,
    LabPosition,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.core.rollback import PRE_PAIRS_COMMIT, short_rollback_blockers
from trading_ai.lab import gate
from trading_ai.lab import longshort as lsr
from trading_ai.lab.data import DAY
from trading_ai.modes import lab_sleeve as ls
from trading_ai.modes.config import short_limits
from trading_ai.research.live import LabTrader
from trading_ai.risk.limits import load_limits, short_limits_dict

LAB = "lab:crypto"
A, B = "BTC/USD", "ETH/USD"
PARAMS = {"entry_z": 2.0, "exit_z": 0.5}
PINNED = ROOT / "deploy" / "rollback" / "pre-pairs-market_limits.yaml"


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _pair(beta: float = 1.0) -> dict:
    return {"a": A, "b": B, "alpha": 0.0, "beta": beta, "mu": 0.0, "sd": 0.01, "half_life": 5.0}


async def _prices(sf, clock, a=50_000.0, b=3_000.0, *, only: str | None = None) -> None:
    if only in (None, A):
        await set_crypto(sf, A, a, clock())
    if only in (None, B):
        await set_crypto(sf, B, b, clock())


async def _alive(sf, clock) -> None:
    async with sf() as s:
        await upsert(s, Heartbeat, [{"service": "research", "ts": clock(), "pid": 1, "status": "ok", "info": {}}],
                     ["service"], ["ts", "status"])
        await s.commit()


async def _finding(sf, *, tool="pairs", state="active", market="crypto", pairs=None, beta=1.0, t0=T0 - 10 * DAY,
                   symbols=(A, B)) -> int:
    async with sf() as s:
        f = LabFinding(key=f"{tool}:{market}:{uuid.uuid4().hex[:8]}", family=f"{tool}:{market}:x", trial_id=0,
                       tool=tool, market=market, symbols=list(symbols), params=dict(PARAMS), params_hash="h", t0=t0,
                       state=state, checks={"60": {"pass": True, "trades": 6, "bars": 60}}, wf_max_drawdown=0.2,
                       sleeve_mult=0.25, created_at=T0, updated_at=T0,
                       pairs=[_pair(beta)] if pairs is None else pairs)
        s.add(f)
        await s.commit()
        return f.id


async def _world(cfg, sf, clock, **kw):
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000.0, "config": trading_cfg([A])}])
    await _prices(sf, clock)
    await _alive(sf, clock)
    led = ledger(cfg, sf, clock, **kw)
    await led.step()
    return led


async def _legs(sf, fid, *, long=A, short=B, long_n=50.0, short_n=50.0, bar=1, now=T0) -> tuple[int, int]:
    async with sf() as s:
        lo = PaperOrder(idempotency_key=ls.order_key(fid, T0 + bar, long, "buy"), book_id=LAB, symbol=long,
                        side="buy", purpose="lab_entry", notional=long_n, reduce_only=False, status="pending",
                        created_by="lab", created_at=now, conditions={})
        so = PaperOrder(idempotency_key=ls.order_key(fid, T0 + bar, short, "short"), book_id=LAB, symbol=short,
                        side="sell", purpose="entry_short", notional=short_n, reduce_only=False, status="pending",
                        created_by="lab", created_at=now, conditions={})
        s.add_all([lo, so])
        await s.commit()
        return lo.id, so.id


async def _exit(sf, fid, sym, side, qty, *, bar=2, now=T0) -> int:
    async with sf() as s:
        o = PaperOrder(idempotency_key=ls.order_key(fid, T0 + bar, sym, side), book_id=LAB, symbol=sym,
                       side="sell" if side == "sell" else "buy", purpose="lab_exit", qty=qty, reduce_only=True,
                       status="pending", created_by="lab", created_at=now, conditions={})
        s.add(o)
        await s.commit()
        return o.id


async def _get(sf, model, key):
    async with sf() as s:
        return await s.get(model, key)


async def _qty(sf, sym) -> float:
    bp = await _get(sf, BookPosition, (LAB, sym))
    return bp.qty if bp is not None else 0.0


async def _fills(sf, *oids) -> list[PaperFill]:
    async with sf() as s:
        return list((await s.execute(select(PaperFill).where(PaperFill.order_id.in_(oids)))).scalars())


async def _identity_ok(sf) -> None:
    async with sf() as s:
        for b in (await s.execute(select(Book))).scalars():
            cost = sum(p.qty * p.avg_price for p in (await s.execute(
                select(BookPosition).where(BookPosition.book_id == b.id))).scalars())
            borrow = float(await s.scalar(select(func.coalesce(func.sum(BorrowCharge.amount), 0.0)).where(
                BorrowCharge.book_id == b.id)) or 0.0)
            assert abs(b.cash + cost - (b.net_contributed + b.realized_pnl)) < 1e-6 + borrow * 0, b.id


async def _open(cfg, sf, clock, beta=1.0, **kw):
    led = await _world(cfg, sf, clock, **kw)
    fid = await _finding(sf, beta=beta)
    await led.step()  # funds the lab book
    lo, so = await _legs(sf, fid, long_n=50.0, short_n=50.0 * beta, now=clock())
    return led, fid, lo, so


# ------------------------------------------------------------------------------------------------ scope
async def test_desk_stays_long_only(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    assert led.limits.market("crypto").lab_short.enabled
    assert short_limits_dict(led.limits)["crypto"]["enabled"] is False
    from trading_ai.risk.limits import order_bounds_dict

    assert short_limits(order_bounds_dict(led.limits), "crypto") is None
    async with sf() as s:
        o = PaperOrder(idempotency_key="desk-short", book_id="trading:crypto", symbol=A, side="sell",
                       purpose="entry_short", notional=100.0, reduce_only=False, status="pending", created_by="desk",
                       created_at=clock(), conditions={})
        s.add(o)
        await s.commit()
        oid = o.id
    assert not await led.process_one(oid)
    o = await _get(sf, PaperOrder, oid)
    assert o.status == "rejected" and "not switched on" in o.status_reason


@pytest.mark.parametrize("case", ["long_only_tool", "not_frozen", "no_partner", "inactive", "bad_ratio", "lab_off"])
async def test_ledger_refuses_bad_pair_legs(cfg, sf, clock, case, tmp_path):
    kw = {}
    if case == "lab_off":
        mp = tmp_path / "market_limits.yaml"
        mp.write_text((ROOT / "config" / "market_limits.yaml").read_text(encoding="utf-8").replace(
            "      enabled: true              # findings", "      enabled: false             # findings"), encoding="utf-8")
        rp = tmp_path / "risk_limits.yaml"
        rp.write_bytes((ROOT / "config" / "risk_limits.yaml").read_bytes())
        led0 = await _world(cfg, sf, clock)
        led0.limits, led0.limits_hash = load_limits(rp)
        assert not led0.limits.market("crypto").lab_short.enabled
        led = led0
    else:
        led = await _world(cfg, sf, clock, **kw)
    tool = "ma_crossover" if case == "long_only_tool" else "pairs"
    pairs = [{**_pair(), "b": "SOL/USD"}] if case == "not_frozen" else None
    fid = await _finding(sf, tool=tool, pairs=pairs, state="confirmed" if case == "inactive" else "active")
    await led.step()
    if case == "no_partner":
        async with sf() as s:
            o = PaperOrder(idempotency_key=ls.order_key(fid, T0 + 1, B, "short"), book_id=LAB, symbol=B, side="sell",
                           purpose="entry_short", notional=50.0, reduce_only=False, status="pending", created_by="lab",
                           created_at=clock(), conditions={})
            s.add(o)
            await s.commit()
            ids = [o.id]
    else:
        ids = list(await _legs(sf, fid, short_n=80.0 if case == "bad_ratio" else 50.0, now=clock()))
    for oid in ids:
        await led.process_one(oid)
    if case == "long_only_tool":  # its buy is an ordinary long-only Lab entry; only the short is refused
        ids = ids[1:]
    for oid in ids:
        o = await _get(sf, PaperOrder, oid)
        assert o.status == "rejected", (case, o.status, o.status_reason)
    assert await _fills(sf, *ids) == []
    assert await _qty(sf, B) == 0


# ------------------------------------------------------------------------------------------------ opening
async def test_both_legs_open_together_in_the_hedge_ratio(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    assert await led.process_one(so)  # either leg brings its partner
    assert not await led.process_one(lo)  # already filled with it: one fill per order
    o_l, o_s = await _get(sf, PaperOrder, lo), await _get(sf, PaperOrder, so)
    assert o_l.status == o_s.status == "filled"
    assert o_l.risk["pair"]["scale"] == pytest.approx(62.5 / 100.0, rel=1e-3)  # ramp x slot x gross cap
    fills = {f.order_id: f for f in await _fills(sf, lo, so)}
    assert len(fills) == 2
    assert fills[lo].notional / fills[so].notional == pytest.approx(1.0, abs=ls.PAIR_TOLERANCE)
    assert fills[so].fee_detail.get("short_open_fee", 0) > 0  # the lab_short open fee
    assert await _qty(sf, A) > 0 and await _qty(sf, B) < 0
    async with sf() as s:
        assert (await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.book_id == LAB))).first() is None
        owners = {p.symbol: p.finding_id for p in (await s.execute(select(LabPosition))).scalars()}
        lab_fills = (await s.execute(select(func.count(LabFill.fill_id)).where(LabFill.finding_id == fid))).scalar()
    assert owners == {A: fid, B: fid} and lab_fills == 2
    await _identity_ok(sf)
    assert any("holds a short" in b for b in await _blockers(sf))


async def _blockers(sf) -> list[str]:
    async with sf() as s:
        return await short_rollback_blockers(s)


async def test_caps_scale_both_legs_together(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf, beta=2.0)
    async with sf() as s:  # a first fill 60 bars ago: full ramp
        s.add(LabFill(fill_id=10**6, finding_id=fid, book_id=LAB, symbol=A, ts=clock() - 61 * DAY))
        f = await s.get(LabFinding, fid)
        f.sleeve_mult = 1.0
        await s.commit()
    await led.step()
    lo, so = await _legs(sf, fid, long_n=250.0 / 3, short_n=500.0 / 3, now=clock())
    assert await led.process_one(lo)
    fills = {f.order_id: f for f in await _fills(sf, lo, so)}
    assert fills[so].notional == pytest.approx(0.25 * 500, rel=0.02)  # the short leg's cap, 25% of the lab book
    assert fills[lo].notional / fills[so].notional == pytest.approx(0.5, rel=ls.PAIR_TOLERANCE)
    assert (await _get(sf, PaperOrder, lo)).risk["pair"]["scale"] == pytest.approx(0.75, rel=0.02)


async def test_fund_brake_halves_both_legs(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    async with sf() as s:
        fs = await s.get(FundState, "crypto")
        if fs is None:
            fs = FundState(market="crypto", updated_at=clock())
            s.add(fs)
        fs.risk_mult, fs.brake_level = 0.5, 2
        await s.commit()
    assert await led.process_one(lo)
    fills = {f.order_id: f for f in await _fills(sf, lo, so)}
    assert fills[lo].notional == pytest.approx(31.25 * 0.5, rel=0.01)
    assert fills[lo].notional / fills[so].notional == pytest.approx(1.0, abs=ls.PAIR_TOLERANCE)


async def test_a_stale_leg_keeps_both_waiting(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    clock.advance(300)
    await _prices(sf, clock, only=A)  # ETH's price is now stale
    assert not await led.process_one(lo)
    for oid in (lo, so):
        o = await _get(sf, PaperOrder, oid)
        assert o.status == "pending" and "pair waits" in o.status_reason
    assert await _fills(sf, lo, so) == []
    await _prices(sf, clock)
    assert await led.process_one(so)
    assert len(await _fills(sf, lo, so)) == 2


@pytest.mark.parametrize("crash_at", [1, 2])  # after the first leg's fill is flushed / after the second's
async def test_a_crash_between_the_legs_leaves_nothing(cfg, sf, clock, crash_at):
    calls = {"n": 0}

    def boom(point: str) -> None:
        if point == "after_fill_flush":
            calls["n"] += 1
            if calls["n"] == crash_at:
                raise RuntimeError("crash")

    led, fid, lo, so = await _open(cfg, sf, clock)
    cash = (await _get(sf, Book, LAB)).cash
    faulty = ledger(cfg, sf, clock, fault=boom)
    assert not await faulty.process_one(lo)
    assert calls["n"] == crash_at
    calls["n"] = 99  # no more faults
    assert await _fills(sf, lo, so) == [] and await _qty(sf, A) == 0 and await _qty(sf, B) == 0
    assert (await _get(sf, Book, LAB)).cash == cash
    assert {(await _get(sf, PaperOrder, o)).status for o in (lo, so)} == {"pending"}
    assert await led.process_one(lo)
    await led.process_orders()
    assert len(await _fills(sf, lo, so)) == 2


async def test_a_pair_out_of_balance_is_rolled_back_and_refused(cfg, sf, clock, monkeypatch):
    import trading_ai.risk.lab_ledger as lab_ledger

    led, fid, lo, so = await _open(cfg, sf, clock)
    cash = (await _get(sf, Book, LAB)).cash
    monkeypatch.setattr(lab_ledger, "PAIR_TOLERANCE", -1.0)  # every filled ratio now counts as out of balance
    assert not await led.process_one(lo)
    assert await _fills(sf, lo, so) == [] and await _qty(sf, A) == 0 and await _qty(sf, B) == 0
    assert (await _get(sf, Book, LAB)).cash == cash
    for oid in (lo, so):
        o = await _get(sf, PaperOrder, oid)
        assert o.status == "rejected" and "in balance" in o.status_reason


# ------------------------------------------------------------------------------------------------ closing
async def test_exits_wait_for_the_partner_then_go_alone(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    qa, qb = await _qty(sf, A), await _qty(sf, B)
    clock.advance(300)
    await _prices(sf, clock, only=A)
    await _alive(sf, clock)
    ea = await _exit(sf, fid, A, "sell", qa, now=clock())
    eb = await _exit(sf, fid, B, "cover", -qb, now=clock())
    assert not await led.process_one(ea)
    assert "closes together" in (await _get(sf, PaperOrder, ea)).status_reason
    clock.advance(ls.PAIR_EXIT_GRACE_S + 1)
    await _prices(sf, clock, only=A)
    assert await led.process_one(ea)  # grace over: it goes alone
    assert await _qty(sf, A) == 0
    await _prices(sf, clock)
    assert await led.process_one(eb)
    assert await _qty(sf, B) == 0
    await _identity_ok(sf)


async def test_an_orphan_leg_is_bought_back_by_the_ledger(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    ea = await _exit(sf, fid, A, "sell", await _qty(sf, A), now=clock())
    assert await led.process_one(ea)
    assert await led.lab.backstop() == 1
    async with sf() as s:
        close = (await s.execute(select(PaperOrder).where(PaperOrder.purpose == "lab_close"))).scalars().one()
    assert close.symbol == B and close.side == "buy" and "partner is closed" in close.conditions["reason"]
    assert await led.process_one(close.id)
    assert await _qty(sf, B) == 0


async def test_pair_stop_closes_both_and_cools_down(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    clock.advance(60)
    await _prices(sf, clock, a=50_000 * 0.94, b=3_000 * 0.94)  # both fall: the hedge holds, nothing closes
    await _alive(sf, clock)
    assert await led.lab.backstop() == 0
    await _prices(sf, clock, a=50_000 * 0.88, b=3_000 * 1.02)  # the pair loses well over 5% of its money
    assert await led.lab.backstop() == 2
    async with sf() as s:
        closes = list((await s.execute(select(PaperOrder).where(PaperOrder.purpose == "lab_close")
                                       .order_by(PaperOrder.symbol))).scalars())
    assert [(c.symbol, c.side, c.conditions["stop"]) for c in closes] == [(A, "sell", True), (B, "buy", True)]
    await led.process_orders()
    assert await _qty(sf, A) == 0 and await _qty(sf, B) == 0
    for sym in (A, B):
        assert (await _get(sf, LabPosition, (LAB, sym))).last_stop_ts == clock()
    lo2, so2 = await _legs(sf, fid, bar=3, now=clock())
    await led.process_one(lo2)
    assert "stopped out" in (await _get(sf, PaperOrder, lo2)).status_reason
    await _identity_ok(sf)
    trader = LabTrader(sf, led.limits, lambda m, s: None, clock)
    async with sf() as s:
        assert await trader.pair_stops(s, await s.get(LabFinding, fid)) == {f"{A}|{B}": 1}


async def test_a_refused_close_does_not_block_a_later_one_that_day(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    clock.advance(60)
    await _alive(sf, clock)
    await _prices(sf, clock, a=50_000 * 0.88, b=3_000 * 1.02)
    assert await led.lab.backstop() == 2
    await _prices(sf, clock)  # back to where it was before the closes are processed: no reason left
    await led.process_orders()
    async with sf() as s:
        refused = list((await s.execute(select(PaperOrder).where(PaperOrder.purpose == "lab_close"))).scalars())
    assert {o.status for o in refused} == {"rejected"} and await _qty(sf, A) > 0
    await _prices(sf, clock, a=50_000 * 0.85, b=3_000 * 1.03)  # later the same day, well past the stop
    assert await led.lab.backstop() == 2
    await led.process_orders()
    assert await _qty(sf, A) == 0 and await _qty(sf, B) == 0


async def test_a_stale_leg_never_fires_the_pair_stop(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    clock.advance(3600)
    await _alive(sf, clock)
    await _prices(sf, clock, a=50_000 * 0.85, only=A)  # ETH has had no price for an hour
    assert await led.lab.backstop() == 0


async def test_borrow_is_charged_to_the_finding_and_in_its_marks(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    clock.advance(3 * 3600)
    await _prices(sf, clock)
    assert await led.accrue_borrow() == 1
    async with sf() as s:
        ch = (await s.execute(select(BorrowCharge))).scalars().one()
    assert ch.finding_id == fid and ch.rate_bps_year == 4400 and ch.symbol == B and ch.amount > 0
    trader = LabTrader(sf, led.limits, lambda m, s: None, clock)
    async with sf() as s:
        f = await s.get(LabFinding, fid)
        assert await trader.mark(s, f, clock() - clock() % DAY, {A: 50_000.0, B: 3_000.0}, clock())
        await s.commit()
        mark = (await s.execute(select(LabMark))).scalars().one()
    cash = held_value = 0.0
    for x in await _fills(sf, lo, so):
        sign = 1.0 if x.side == "buy" else -1.0
        cash -= sign * x.notional + x.fee
        held_value += sign * x.qty * (50_000.0 if x.symbol == A else 3_000.0)
    assert mark.pnl == pytest.approx(cash + held_value - ch.amount, abs=1e-9)


# ------------------------------------------------------------------------------------------------ research side
def _old_pair_weights(logp, pairs, a, b, entry_z, exit_z):
    w = np.zeros_like(logp)
    g = 1.0 / len(pairs)
    for p in pairs:
        z = (logp[a:b, p.a] - p.alpha - p.beta * logp[a:b, p.b] - p.mu) / p.sd
        pos, locked = 0, False
        for k, zt in enumerate(z):
            if locked and abs(zt) < entry_z:
                locked = False
            if pos != 0 and (abs(zt) > lsr.STOP_Z or (pos == 1 and zt >= -exit_z) or (pos == -1 and zt <= exit_z)):
                locked = abs(zt) > lsr.STOP_Z
                pos = 0
            if pos == 0 and not locked and abs(zt) <= lsr.STOP_Z:
                pos = -1 if zt > entry_z else (1 if zt < -entry_z else 0)
            if pos:
                w[a + k, p.a] += pos * g / (1 + p.beta)
                w[a + k, p.b] -= pos * g * p.beta / (1 + p.beta)
    return w


def _cointegrated(n=400, seed=7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    x = np.cumsum(rng.normal(0, 0.02, n)) + np.log(100)
    e = np.zeros(n)
    for t in range(1, n):
        e[t] = 0.7 * e[t - 1] + rng.normal(0, 0.01)
    y = 0.2 + 0.9 * x + e
    z = np.cumsum(rng.normal(0, 0.02, n)) + np.log(50)
    return np.exp(np.column_stack([y, x, z]))


def test_pair_weights_unchanged_and_gate_counts_pair_trades():
    px = _cointegrated()
    logp = np.log(px)
    pairs, _ = lsr.select_pairs(logp, 0, 250)
    assert pairs
    assert np.array_equal(lsr.pair_weights(logp, pairs, 249, 400, 2.0, 0.5),
                          _old_pair_weights(logp, pairs, 249, 400, 2.0, 0.5))
    ts = np.arange(len(px), dtype=float) * DAY
    setup = lsr.setup_for("crypto", ("A", "B", "C"), 365.0, 80.0)
    fw = gate.forward_longshort("pairs", PARAMS, px, ts, setup, 250, 400)
    rets = np.vstack([np.zeros((1, 3)), px[1:] / px[:-1] - 1.0])
    entries = lsr._run(lsr.pair_weights(logp, pairs, 249, 400, 2.0, 0.5), rets, ts, 249, 400).entries
    assert fw.trades == entries // 2 and entries % 2 == 0
    assert gate.check(gate.Forward(fw.returns, 3, None))["pass"] is False  # 3 pair trades are not enough
    frozen = lsr.freeze_pairs(pairs, ("A", "B", "C"))
    back = lsr.thaw_pair(frozen[0], ("A", "B", "C"))
    assert back is not None and (back.a, back.b, back.beta) == (pairs[0].a, pairs[0].b, pairs[0].beta)


async def test_confirmation_freezes_the_pairs_the_forward_test_traded(sf, monkeypatch):
    import trading_ai.research.cycle as cycle

    px = _cointegrated()
    syms = ("AAA/USD", "BBB/USD", "CCC/USD")
    ts = T0 - (len(px) - 1) * DAY + np.arange(len(px), dtype=float) * DAY
    d = SimpleNamespace(ts=ts, closes=px, setup=SimpleNamespace(symbols=syms))
    research = cycle.Research(sf, load_limits(ROOT / "config" / "risk_limits.yaml")[0], clock=lambda: T0)

    async def data(market, symbols):
        return d

    research.data = data  # type: ignore[method-assign]
    good = gate.Forward(np.tile([0.01, 0.004], 30), 6, None)
    monkeypatch.setattr(cycle, "forward_of", lambda *a: good)
    fid = await _finding(sf, state="candidate", pairs=[], t0=float(ts[249]), symbols=syms)
    out = await research.check_one(fid)
    assert out and out["state"] == "confirmed"
    found, _ = lsr.select_pairs(np.log(px), 0, 250)
    assert (await _get(sf, LabFinding, fid)).pairs == lsr.freeze_pairs(found, syms) != []


async def test_promotion_needs_frozen_pairs_and_lab_shorts(cfg, sf, clock, limits):
    ok = await _finding(sf, state="confirmed")
    none = await _finding(sf, state="confirmed", pairs=[])
    us = await _finding(sf, state="confirmed", market="us", symbols=("US:SPY", "US:QQQ"),
                        pairs=[{**_pair(), "a": "US:SPY", "b": "US:QQQ"}])
    sa = await _finding(sf, tool="stat_arb", state="confirmed")
    full = load_limits(ROOT / "config" / "risk_limits.yaml")[0]
    made = await LabTrader(sf, full, lambda m, s: None, clock).promote()
    assert made == [ok]
    for fid in (none, us, sa):
        assert (await _get(sf, LabFinding, fid)).state == "confirmed"


def _data(closes_a: np.ndarray, closes_b: np.ndarray, start: float) -> SimpleNamespace:
    ts = start + np.arange(len(closes_a), dtype=float) * DAY
    return SimpleNamespace(ts=ts, setup=SimpleNamespace(symbols=(A, B)),
                           closes=np.column_stack([closes_a, closes_b]))


async def test_research_writes_both_legs_then_closes_both(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    t0 = T0 - 20 * DAY
    fid = await _finding(sf, t0=t0)
    await led.step()
    trader = LabTrader(sf, led.limits, lambda m, s: None, clock)
    n = 22
    zs = np.zeros(n)
    zs[-1] = -2.5  # the gap has just stretched: the replay buys the spread (A long, B short)
    b = np.full(n, 3_000.0)
    a = b * np.exp(zs * 0.01)
    d = _data(a, b, T0 - (n - 1) * DAY)
    keys = await trader.pair_orders(fid, "crypto", d)
    async with sf() as s:
        rows = list((await s.execute(select(PaperOrder).where(PaperOrder.idempotency_key.in_(keys)))).scalars())
    assert sorted((o.symbol, o.side, o.purpose) for o in rows) == [(A, "buy", "lab_entry"), (B, "sell", "entry_short")]
    assert len({o.expires_at for o in rows}) == 1 and len({ls.parse_order_key(o.idempotency_key)[1] for o in rows}) == 1
    assert rows[0].notional == pytest.approx(rows[1].notional)  # hedge ratio 1
    assert await trader.pair_orders(fid, "crypto", d) == []  # replay: nothing new
    await led.process_orders()
    assert await _qty(sf, A) > 0 and await _qty(sf, B) < 0
    zs2 = np.append(zs, 0.0)  # back to normal: close both
    b2 = np.full(n + 1, 3_000.0)
    d2 = _data(b2 * np.exp(zs2 * 0.01), b2, T0 - (n - 1) * DAY)
    keys = await trader.pair_orders(fid, "crypto", d2)
    async with sf() as s:
        rows = list((await s.execute(select(PaperOrder).where(PaperOrder.idempotency_key.in_(keys)))).scalars())
    assert sorted((o.symbol, o.side, o.purpose) for o in rows) == [(A, "sell", "lab_exit"), (B, "buy", "lab_exit")]
    await led.process_orders()
    assert await _qty(sf, A) == 0 and await _qty(sf, B) == 0


async def test_stale_pairs_retire_and_broken_pairs_demote(cfg, sf, clock):
    old = await _finding(sf)
    broken = await _finding(sf)
    trader = LabTrader(sf, load_limits(ROOT / "config" / "risk_limits.yaml")[0], lambda m, s: None, clock)
    async with sf() as s:
        f = await s.get(LabFinding, old)
        assert "retired after" in (await trader.judge(s, f, T0, T0, age=ls.PAIR_MAX_AGE_BARS))
        assert f.state == "retired"
        g = await s.get(LabFinding, broken)
        trader.pair_stops = lambda s_, f_: _stops(f_)  # type: ignore[method-assign]
        assert "relationship broke" in (await trader.judge(s, g, T0, T0, age=10))
        assert g.state == "demoted" and g.live["dropped"] == [f"{A}|{B}"]


async def _stops(f) -> dict[str, int]:
    return {f"{p['a']}|{p['b']}": ls.PAIR_MAX_STOPS for p in f.pairs}


# ------------------------------------------------------------------------------------------------ plain words
async def test_findings_explain_pairs_in_plain_words(cfg, sf, clock):
    led, fid, lo, so = await _open(cfg, sf, clock)
    await led.process_one(lo)
    ctx = SimpleNamespace(limits=led.limits)
    async with sf() as s:
        view = await _pairs_view(s, await s.get(LabFinding, fid), ctx)
    p = view["pairs"][0]
    assert p["status"] == "open" and p["headline"].startswith("Long BTC / short ETH: a bet that BTC does better")
    assert p["money"].startswith("Equal money on each side") and "Paper money only" in p["money"]
    assert "closes both sides together" in p["exit"].lower() and "5%" in p["exit"]
    assert view["summary"].startswith("Passed the Lab's checks and 6 pair trades on 60 days")
    other = await _finding(sf, beta=0.92, state="candidate")
    us = await _finding(sf, state="candidate", market="us", pairs=[{**_pair(), "a": "US:SPY", "b": "US:QQQ"}])
    async with sf() as s:
        v2 = await _pairs_view(s, await s.get(LabFinding, other), ctx)
        v3 = await _pairs_view(s, await s.get(LabFinding, us), ctx)
    assert v2["pairs"][0]["status"] == "waiting" and "Equal money" not in str(v2)
    assert v2["summary"].startswith("Paper shorts are on for crypto Lab pairs only")
    assert v3["summary"] == "Research only: short selling is off for US."


# ------------------------------------------------------------------------------------------------ rollback, schema
def _git_show(spec: str) -> bytes:
    done = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True)
    if done.returncode != 0:  # a public copy starts with fresh history: the old commits are not in it
        pytest.skip(f"{spec.split(':')[0]} is not in this clone's history")
    return done.stdout


def test_pre_pairs_image_accepts_the_pinned_file_and_refuses_lab_shorts():
    assert PINNED.read_bytes() == _git_show(f"{PRE_PAIRS_COMMIT}:config/market_limits.yaml")
    source = _git_show(f"{PRE_PAIRS_COMMIT}:src/trading_ai/risk/limits.py").decode("utf-8")
    module = types.ModuleType("pre_pairs_limits")
    sys.modules["pre_pairs_limits"] = module
    exec(compile(source, "pre_pairs_limits.py", "exec"), module.__dict__)  # noqa: S102 - trusted repo history
    module.load_limits(ROOT / "config" / "risk_limits.yaml", PINNED)
    with pytest.raises(Exception, match="lab_short"):
        module.load_limits(ROOT / "config" / "risk_limits.yaml", ROOT / "config" / "market_limits.yaml")


async def test_migration_step_10_is_additive_and_rechecks_pairs(sf):
    async with sf() as s:
        s.add(LabFinding(key="k1", family="pairs:crypto:x", trial_id=0, tool="pairs", market="crypto",
                         symbols=[A, B], params=dict(PARAMS), params_hash="h", t0=T0, state="confirmed",
                         checks={"60": {"pass": True}}, sleeve_mult=0.0, created_at=T0, updated_at=T0,
                         confirmed_at=T0))
        await s.commit()
    engine = sf.kw["bind"]
    async with engine.begin() as conn:
        first = await _v10_lab_pairs(conn)
    async with engine.begin() as conn:
        again = await _v10_lab_pairs(conn)
    assert again["columns"] == [] and first["pairs_findings_rechecked"] == 1
    f = await _get(sf, LabFinding, 1)
    assert f.state == "candidate" and f.checks == {} and f.confirmed_at is None


def test_hard_limits_files_untouched():
    assert (ROOT / "config" / "risk_limits.yaml").read_bytes() == _git_show("HEAD:config/risk_limits.yaml")
    assert Path(ROOT / "deploy" / "rollback" / "pre-short-market_limits.yaml").exists()

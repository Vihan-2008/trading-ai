"""The Strategy Lab's paper sleeve (docs/LAB_GATE_EVAL.md, phase B): funding, the ledger's checks on Lab orders,
ownership, the backstop, the control cascade, rollback blockers and the research side end to end."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import func, select

from tests.v2_helpers import ROOT, T0, Clock, ledger, set_crypto, setup_books, trading_cfg
from trading_ai.core.db import upsert
from trading_ai.core.models import (
    Book,
    BookControl,
    BookPosition,
    Candle,
    CashMovement,
    Heartbeat,
    LabFill,
    LabFinding,
    LabMark,
    LabPosition,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.core.ops import KILL_SWITCH, set_state
from trading_ai.core.rollback import short_rollback_blockers
from trading_ai.lab.data import DAILY, DAY
from trading_ai.modes import lab_sleeve as ls
from trading_ai.modes.requests import (
    request_control,
    request_lab_mode,
    request_movement,
    request_transfer,
)
from trading_ai.research.live import LabTrader
from trading_ai.risk.limits import load_limits

SRC = ROOT / "src" / "trading_ai"
SYMS = ["BTC/USD", "ETH/USD"]
LAB = "lab:crypto"
PARAMS = {"ma_crossover": {"fast": 5.0, "slow": 30.0, "use_ema": 0.0},
          "trend_following": {"fast_ema": 12.0, "slow_ema": 48.0, "vol_lookback": 20.0},
          "mean_reversion": {"rsi_period": 14.0, "entry_rsi": 30.0, "exit_rsi": 50.0, "trend_ema": 50.0}}


@pytest.fixture
def clock() -> Clock:
    return Clock()


async def _prices(sf, clock, btc=50_000.0, eth=3_000.0) -> None:
    await set_crypto(sf, "BTC/USD", btc, clock())
    await set_crypto(sf, "ETH/USD", eth, clock())


async def _research_alive(sf, clock) -> None:
    async with sf() as s:
        await upsert(s, Heartbeat, [{"service": "research", "ts": clock(), "pid": 1, "status": "ok", "info": {}}],
                     ["service"], ["ts", "status"])
        await s.commit()


async def _finding(sf, *, tool="ma_crossover", state="active", symbols=SYMS, market="crypto", mult=0.25) -> int:
    async with sf() as s:
        f = LabFinding(key=f"{tool}:{market}:{len(symbols)}:{state}:{uuid.uuid4().hex[:8]}", family=f"{tool}:{market}:x", trial_id=0,
                       tool=tool, market=market, symbols=symbols, params=PARAMS.get(tool, {}),
                       params_hash="h", t0=T0 - 200 * DAY, state=state, checks={}, wf_max_drawdown=0.2,
                       sleeve_mult=mult, created_at=T0, updated_at=T0)
        s.add(f)
        await s.commit()
        return f.id


async def _world(cfg, sf, clock, capital=10_000.0):
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": capital, "config": trading_cfg(["BTC/USD"])}])
    await _prices(sf, clock)
    await _research_alive(sf, clock)
    led = ledger(cfg, sf, clock)
    await led.step()  # enable + allocate
    return led


async def _entry(sf, fid, sym="BTC/USD", notional=100.0, bar=1, *, book=LAB, created_by="lab", purpose="lab_entry",
                 key=None, now=T0) -> int:
    async with sf() as s:
        o = PaperOrder(idempotency_key=key or ls.order_key(fid, T0 + bar, sym, "buy"), book_id=book, symbol=sym,
                       side="buy", purpose=purpose, notional=notional, reduce_only=False, status="pending",
                       created_by=created_by, created_at=now, conditions={})
        s.add(o)
        await s.commit()
        return o.id


async def _exit(sf, fid, sym="BTC/USD", qty=None, bar=2, now=T0) -> int:
    async with sf() as s:
        o = PaperOrder(idempotency_key=ls.order_key(fid, T0 + bar, sym, "sell"), book_id=LAB, symbol=sym,
                       side="sell", purpose="lab_exit", qty=qty, reduce_only=True, status="pending", created_by="lab",
                       created_at=now, conditions={})
        s.add(o)
        await s.commit()
        return o.id


async def _order(sf, oid) -> PaperOrder:
    async with sf() as s:
        o = await s.get(PaperOrder, oid)
        assert o is not None
        return o


async def _book(sf, bid) -> Book | None:
    async with sf() as s:
        return await s.get(Book, bid)


async def _identity_ok(sf) -> None:
    """Per book: cash + sum(qty * avg_cost) == net contributed + realized (fees inside realized and cost)."""
    async with sf() as s:
        for b in (await s.execute(select(Book))).scalars():
            cost = sum(p.qty * p.avg_price for p in (await s.execute(
                select(BookPosition).where(BookPosition.book_id == b.id))).scalars())
            assert abs(b.cash + cost - (b.net_contributed + b.realized_pnl)) < 1e-6, b.id


# ---------------------------------------------------------------------------------------------------- funding
async def test_no_active_finding_creates_no_lab_book(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _finding(sf, state="confirmed")
    await led.step()
    assert await _book(sf, LAB) is None


async def test_funding_moves_one_slot_once_a_day_and_keeps_identities(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _finding(sf)
    await led.step()
    await led.step()  # the same day: no second top-up
    lab, tr = await _book(sf, LAB), await _book(sf, "trading:crypto")
    assert lab is not None and tr is not None
    assert lab.cash == pytest.approx(500.0)  # one finding: 5% of the 10,000 (slot capped at 5%)
    assert tr.cash == pytest.approx(9_500.0)
    assert lab.net_contributed + tr.net_contributed == pytest.approx(10_000.0)
    assert (lab.mode, lab.status) == ("trading", "active")
    async with sf() as s:
        rows = (await s.execute(select(CashMovement).where(CashMovement.idempotency_key.like("labfund:%")))).scalars().all()
    assert len(rows) == 2 and {r.status for r in rows} == {"applied"}
    await _identity_ok(sf)


async def test_two_findings_share_ten_percent(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    await _finding(sf)
    await _finding(sf, tool="trend_following")
    await led.step()
    assert (await _book(sf, LAB)).cash == pytest.approx(1_000.0)


async def test_mode_off_closes_sweeps_and_disables(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    oid = await _entry(sf, fid, now=clock())
    await led.step()
    assert (await _order(sf, oid)).status == "filled"
    async with sf() as s:
        await request_lab_mode(s, "crypto", "off", "user")
        await s.commit()
    clock.advance(30)
    await _prices(sf, clock)
    await led.step()  # disables, writes the close and fills it, sweeps the cash that frees up
    await led.step()
    lab, tr = await _book(sf, LAB), await _book(sf, "trading:crypto")
    async with sf() as s:
        held = (await s.get(BookPosition, (LAB, "BTC/USD"))).qty
    assert lab.status == "disabled" and abs(held) < 1e-12 and lab.cash < 0.01
    assert tr.cash + lab.cash == pytest.approx(10_000.0 + lab.realized_pnl, abs=1e-6)
    await _identity_ok(sf)


async def test_sweep_after_a_loss_does_not_halt_the_lab_book(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.step(), await _entry(sf, fid, notional=60.0, now=clock())
    await led.step()
    clock.advance(30)
    await _prices(sf, clock, btc=48_500.0)  # -3%: above the 5% stop
    async with sf() as s:
        await s.execute(LabFinding.__table__.update().values(state="demoted"))
        await s.commit()
    await led.step()
    await led.step()
    await led.mark_books(force_snapshot=True)
    lab = await _book(sf, LAB)
    assert lab.halted_reason is None and lab.cash < 0.01
    # a new finding is funded again and trades
    clock.advance(DAY)
    await _prices(sf, clock)
    await _research_alive(sf, clock)
    fid2 = await _finding(sf, tool="trend_following")
    await led.step()
    oid = await _entry(sf, fid2, bar=9, notional=20.0, now=clock())
    await led.step()
    assert (await _order(sf, oid)).status == "filled"


# ---------------------------------------------------------------------------------------------------- entries
async def test_entry_is_resized_owned_stopped_and_filled_once(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    oid = await _entry(sf, fid, notional=1_000.0, now=clock())
    assert await led.process_one(oid) and not await led.process_one(oid)  # replay: one fill only
    o = await _order(sf, oid)
    assert o.status == "filled" and o.notional == pytest.approx(0.25 * 500 * 0.5)  # ramp x slot x gross cap
    assert o.risk["lab_resized"]["asked"] == 1_000.0
    async with sf() as s:
        fills = (await s.execute(select(PaperFill).where(PaperFill.order_id == oid))).scalars().all()
        lf = await s.get(LabFill, fills[0].id)
        pos = await s.get(LabPosition, (LAB, "BTC/USD"))
        stop = (await s.execute(select(ProtectiveOrder).where(ProtectiveOrder.book_id == LAB))).scalars().all()
    assert len(fills) == 1 and lf.finding_id == fid and pos.finding_id == fid
    assert [p.kind for p in stop] == ["stop"] and stop[0].trigger_price == pytest.approx(fills[0].price * 0.95)
    # the finding's share is used up: a second entry is refused
    oid2 = await _entry(sf, fid, bar=2, now=clock())
    await led.process_one(oid2)
    assert "already holds its share" in (await _order(sf, oid2)).status_reason
    await _identity_ok(sf)


@pytest.mark.parametrize("case", ["inactive", "symbol", "tool", "mode", "owner", "not_lab", "creator", "desk_in_lab",
                                  "short_in_lab", "lab_in_trading", "forged_exit"])
async def test_ledger_refuses_bad_lab_orders(cfg, sf, clock, case):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    other = await _finding(sf, tool="trend_following")
    await led.step()
    now = clock()
    if case == "inactive":
        oid = await _entry(sf, await _finding(sf, tool="mean_reversion", state="confirmed"), now=now)
    elif case == "symbol":
        oid = await _entry(sf, fid, sym="SOL/USD", now=now)
    elif case == "tool":
        oid = await _entry(sf, await _finding(sf, tool="pairs"), now=now)
    elif case == "mode":
        async with sf() as s:
            await request_lab_mode(s, "crypto", "off", "user")
            await s.commit()
        oid = await _entry(sf, fid, now=now)
    elif case == "owner":
        first = await _entry(sf, other, now=now)
        await led.process_one(first)
        assert (await _order(sf, first)).status == "filled"
        oid = await _entry(sf, fid, now=now)
    elif case == "not_lab":
        oid = await _entry(sf, fid, key="desk:1:BTC/USD", now=now)
    elif case == "creator":
        oid = await _entry(sf, fid, created_by="user", now=now)
    elif case == "desk_in_lab":
        oid = await _entry(sf, fid, purpose="entry", now=now)
    elif case == "short_in_lab":
        async with sf() as s:
            o = PaperOrder(idempotency_key=ls.order_key(fid, T0, "BTC/USD", "sell"), book_id=LAB, symbol="BTC/USD",
                           side="sell", purpose="entry_short", notional=10.0, reduce_only=False, status="pending",
                           created_by="lab", created_at=now, conditions={})
            s.add(o)
            await s.commit()
            oid = o.id
    elif case == "lab_in_trading":
        oid = await _entry(sf, fid, book="trading:crypto", now=now)
    else:  # a Lab exit for a holding another finding owns
        first = await _entry(sf, other, now=now)
        await led.process_one(first)
        oid = await _exit(sf, fid, now=now)
    await led.process_one(oid)
    assert (await _order(sf, oid)).status == "rejected", case


async def test_exits_fill_under_pause_and_kill_switch(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": True, "reason": "test"}, "test")
        await request_control(s, "trading:crypto", "pause", "user")
        await s.commit()
    await led.apply_controls()
    await led.lab.funding()
    assert (await _book(sf, LAB)).status == "paused"
    blocked = await _entry(sf, fid, bar=3, now=clock())
    out = await _exit(sf, fid, now=clock())
    await led.process_orders()
    assert (await _order(sf, out)).status == "filled"
    assert (await _order(sf, blocked)).status in ("rejected", "cancelled")
    async with sf() as s:
        assert (await s.get(LabPosition, (LAB, "BTC/USD"))).finding_id is None


async def test_stop_out_starts_a_cooldown(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    clock.advance(30)
    await _prices(sf, clock, btc=47_000.0)  # -6%: the 5% stop fires
    await led.step()
    await led.step()
    async with sf() as s:
        pos = await s.get(LabPosition, (LAB, "BTC/USD"))
        stop_fill = (await s.execute(select(PaperFill).where(PaperFill.book_id == LAB, PaperFill.side == "sell"))).scalars().one()
        lf = await s.get(LabFill, stop_fill.id)
    assert pos.finding_id is None and pos.last_stop_ts == clock() and lf.finding_id == fid
    again = await _entry(sf, fid, bar=5, now=clock())
    await led.process_one(again)
    assert "cooling down" in (await _order(sf, again)).status_reason or "stopped out" in (await _order(sf, again)).status_reason
    clock.advance(ls.COOLDOWN_BARS * DAY + 60)
    await _prices(sf, clock, btc=47_000.0)
    await _research_alive(sf, clock)
    later = await _entry(sf, fid, bar=99, notional=20.0, now=clock())
    await led.process_one(later)
    assert (await _order(sf, later)).status == "filled"


# ---------------------------------------------------------------------------------------------------- backstop
@pytest.mark.parametrize("why", ["demoted", "silent"])
async def test_backstop_closes_holdings(cfg, sf, clock, why):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    if why == "demoted":
        async with sf() as s:
            (await s.get(LabFinding, fid)).state = "demoted"
            await s.commit()
        clock.advance(30)
    else:
        clock.advance(ls.STALE_RESEARCH_BARS * DAY + 60)
    await _prices(sf, clock)
    await led.step()
    async with sf() as s:
        close = (await s.execute(select(PaperOrder).where(PaperOrder.purpose == "lab_close"))).scalars().one()
        held = (await s.get(BookPosition, (LAB, "BTC/USD"))).qty
    assert close.status == "filled" and abs(held) < 1e-12 and close.created_by == "ledger"


async def test_forged_close_is_refused_while_the_finding_is_healthy(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    async with sf() as s:
        o = PaperOrder(idempotency_key=f"labclose:{LAB}:BTC/USD:2026-11-13", book_id=LAB, symbol="BTC/USD",
                       side="sell", purpose="lab_close", reduce_only=True, status="pending", created_by="ledger",
                       created_at=clock(), conditions={})
        s.add(o)
        await s.commit()
        oid = o.id
    await led.process_one(oid)
    assert (await _order(sf, oid)).status == "rejected"


# ---------------------------------------------------------------------------------------------------- isolation
async def test_lab_book_cannot_be_created_or_funded_from_outside(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    async with sf() as s:
        await request_movement(s, "m1", LAB, "contribution", 100.0, "user")
        await request_transfer(s, "t1", "trading:crypto", LAB, 100.0, "user")
        await request_control(s, LAB, "enable", "user")
        await s.commit()
    oid = await _entry(sf, 1, now=clock())
    await led.step()  # nothing raises
    assert await _book(sf, LAB) is None
    async with sf() as s:
        mv = (await s.execute(select(CashMovement).where(CashMovement.book_id == LAB))).scalars().all()
        ctl = (await s.execute(select(BookControl).where(BookControl.book_id == LAB))).scalars().one()
    assert mv and all(m.status == "rejected" for m in mv) and ctl.status == "rejected"
    assert (await _order(sf, oid)).status == "rejected"
    assert (await _book(sf, "trading:crypto")).cash == pytest.approx(10_000.0)


async def test_pause_and_flatten_cascade_to_the_lab_book(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    pending = await _entry(sf, fid, sym="ETH/USD", bar=4, now=clock())
    async with sf() as s:
        await request_control(s, "trading:crypto", "pause", "user", flatten=True)
        await s.commit()
    await led.step()
    async with sf() as s:
        held = (await s.get(BookPosition, (LAB, "BTC/USD"))).qty
    assert (await _book(sf, LAB)).status == "paused" and abs(held) < 1e-12
    assert (await _order(sf, pending)).status == "cancelled"
    async with sf() as s:
        await request_control(s, "trading:crypto", "resume", "user")
        await s.commit()
    await led.step()
    assert (await _book(sf, LAB)).status == "active"


async def test_rollback_check_blocks_while_the_lab_book_holds_anything(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    async with sf() as s:
        assert await short_rollback_blockers(s) == []
    fid = await _finding(sf)
    await led.step()
    await _entry(sf, fid, now=clock())
    async with sf() as s:
        out = await short_rollback_blockers(s)
    assert any("still holds" in x for x in out) and any("Lab order" in x for x in out)
    async with sf() as s:
        await request_lab_mode(s, "crypto", "off", "user")
        await s.commit()
    await led.step()
    await led.step()
    async with sf() as s:
        assert await short_rollback_blockers(s) == []


def test_nothing_that_trades_imports_research_and_risk_stays_clean():
    for pkg in ("risk", "modes", "desk", "orchestrator", "agents", "llm"):
        for f in (SRC / pkg).rglob("*.py"):
            tree = ast.parse(f.read_text(encoding="utf-8"))
            mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            assert not any(m.startswith(("trading_ai.research", "trading_ai.lab")) for m in mods), f


def test_research_writes_only_lab_order_requests():
    """research/live.py may read books and fills, and may only insert PaperOrder rows created by the Lab."""
    tree = ast.parse((SRC / "research" / "live.py").read_text(encoding="utf-8"))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"update", "delete", "CashMovement", "ProtectiveOrder", "BookControl", "ModeConfig"}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "insert_ignore"]
    assert {c.args[1].id for c in calls} == {"PaperOrder", "LabMark"}
    src = (SRC / "research" / "live.py").read_text(encoding="utf-8")
    assert '"created_by": "lab"' in src and "cash" not in {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                                                          and isinstance(n.ctx, ast.Store)}


# ---------------------------------------------------------------------------------------------------- research side
async def _daily(sf, closes: dict[str, np.ndarray], start: float) -> None:
    async with sf() as s:
        for sym, c in closes.items():
            for i, v in enumerate(c):
                s.add(Candle(symbol=sym, interval_min=DAILY, ts=start + i * DAY, open=float(v), high=float(v) * 1.001,
                             low=float(v) * 0.999, close=float(v), volume=1.0))
        await s.commit()


def _trend(n: int, start: float, step: float) -> np.ndarray:
    return start * np.cumprod(np.full(n, 1 + step))


async def _trader(sf, clock):
    from trading_ai.research.cycle import Research

    limits, _ = load_limits(ROOT / "config" / "risk_limits.yaml")
    return Research(sf, limits, clock=clock).live


@pytest.mark.parametrize("capital", [10_000.0, 1_000.0])
async def test_research_promotes_writes_orders_ledger_fills_and_marks(cfg, sf, clock, capital):
    n = 400
    start = T0 - n * DAY - (T0 % DAY)
    await _daily(sf, {"BTC/USD": _trend(n, 30_000, 0.002), "ETH/USD": _trend(n, 2_000, 0.002)}, start)
    led = await _world(cfg, sf, clock, capital=capital)
    fid = await _finding(sf, state="confirmed", mult=0.0)
    trader: LabTrader = await _trader(sf, clock)
    out = await trader.step()
    assert out["promoted"] == [fid]
    await led.step()  # funds the lab book
    out = await trader.step()
    orders = [k for o in out["orders"] for k in o["orders"]]
    async with sf() as s:
        f = await s.get(LabFinding, fid)
        rows = (await s.execute(select(PaperOrder).where(PaperOrder.book_id == LAB))).scalars().all()
    assert f.state == "active" and f.sleeve_mult == 0.25
    # capital 10,000: 62.50 for the finding, 31.25 a symbol; 1,000: 6.25, 3.13 a symbol (both above crypto's 0.50)
    assert len(orders) == 2 and all(r.purpose == "lab_entry" and r.created_by == "lab" for r in rows)
    cap = 0.25 * ls.slot(capital, 1) * 0.5
    assert sum(r.notional for r in rows) == pytest.approx(cap, rel=0.05)
    await _prices(sf, clock, btc=float(_trend(n, 30_000, 0.002)[-1]), eth=float(_trend(n, 2_000, 0.002)[-1]))
    await led.step()
    async with sf() as s:
        filled = (await s.execute(select(func.count(PaperOrder.id)).where(PaperOrder.book_id == LAB,
                                                                          PaperOrder.status == "filled"))).scalar()
    assert filled == 2
    assert await trader.step() and await trader.step()  # replays write nothing new
    async with sf() as s:
        assert (await s.execute(select(func.count(PaperOrder.id)).where(PaperOrder.book_id == LAB))).scalar() == 2
    # the next closed bar is marked from the ledger's fills
    clock.advance(DAY)
    await _daily(sf, {"BTC/USD": _trend(n + 1, 30_000, 0.002)[-1:], "ETH/USD": _trend(n + 1, 2_000, 0.002)[-1:]},
                 start + n * DAY)
    await trader.step()
    async with sf() as s:
        marks = (await s.execute(select(LabMark).where(LabMark.finding_id == fid))).scalars().all()
    assert marks and all(m.capital > 0 for m in marks)
    await _identity_ok(sf)


async def test_bad_live_results_demote(cfg, sf, clock):
    fid = await _finding(sf)
    async with sf() as s:
        for i in range(25):
            s.add(LabMark(finding_id=fid, bar_ts=T0 + i * DAY, pnl=-float(i), capital=100.0,
                          ret=-0.01 + (0.002 if i % 2 else 0.0), created_at=T0))
        await s.commit()
    trader = await _trader(sf, clock)
    async with sf() as s:
        f = await s.get(LabFinding, fid)
        why = await trader.judge(s, f, T0 + 30 * DAY, clock())
        await s.commit()
    assert why and "below zero" in why
    async with sf() as s:
        f = await s.get(LabFinding, fid)
    assert f.state == "demoted" and f.ended_bar_ts == T0 + 30 * DAY


async def test_good_live_results_ramp_up(cfg, sf, clock):
    fid = await _finding(sf)
    rng = np.random.default_rng(5)
    async with sf() as s:
        for i in range(30):
            s.add(LabMark(finding_id=fid, bar_ts=T0 + i * DAY, pnl=0.0, capital=100.0,
                          ret=float(0.002 + rng.normal(0, 0.003)), created_at=T0))
        await s.commit()
    trader = await _trader(sf, clock)
    async with sf() as s:
        f = await s.get(LabFinding, fid)
        assert await trader.judge(s, f, T0 + 30 * DAY, clock()) is None
        await s.commit()
    async with sf() as s:
        assert (await s.get(LabFinding, fid)).sleeve_mult == 0.5


def test_sleeve_rules():
    assert ls.slot(10_000, 1) == 500 and ls.slot(10_000, 4) == 250 and ls.slot(0, 1) == 0
    day = ls.BAR_SECONDS["crypto"]
    assert ls.ramp_clamp("crypto", None, T0) == 0.25
    assert ls.ramp_clamp("crypto", T0, T0 + 31 * day) == 0.5 and ls.ramp_clamp("crypto", T0, T0 + 61 * day) == 1.0
    assert ls.effective_mult(1.0, "crypto", T0, T0 + day) == 0.25  # the time clamp wins
    assert ls.parse_order_key(ls.order_key(7, 1.7e9, "US:SPY", "buy")) == (7, 1_700_000_000, "US:SPY", "buy")
    assert ls.parse_order_key("lab:x:1:BTC/USD:buy") is None and ls.parse_order_key("flatten:1:x") is None
    assert Path(ROOT / "config" / "risk_limits.yaml").exists()


# ---------------------------------------------------------------------------------------------------- review follow-ups
async def test_api_with_a_funded_lab_book(cfg, sf, clock):
    import httpx

    from tests.test_lab import _app

    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    app = _app(cfg, sf)
    h = {"X-Trading-AI": "1"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        ov = (await c.get("/api/v2/overview")).json()
        mk = (await c.get("/api/v2/markets/crypto")).json()
        fi = (await c.get("/api/v2/lab/findings")).json()
        ok = await c.post("/api/v2/lab/mode", json={"market": "crypto", "mode": "off"}, headers=h)
        bad = await c.post("/api/v2/lab/mode", json={"market": "in", "mode": "off"}, headers=h)
        nohdr = await c.post("/api/v2/lab/mode", json={"market": "crypto", "mode": "off"})
    assert [b["id"] for b in ov["books"]] == ["trading:crypto"] and [b["id"] for b in ov["lab_books"]] == [LAB]
    assert ov["combined"]["equity"] == pytest.approx(sum(b["equity"] for b in ov["books"] + ov["lab_books"]))
    assert [b["id"] for b in mk["books"]] == ["trading:crypto"] and mk["lab_book"]["id"] == LAB
    assert fi["trading"]["crypto"]["positions"][0]["finding"] == fid and fi["trading"]["crypto"]["mode"] == "auto"
    assert ok.status_code == 200 and bad.status_code == 422 and nohdr.status_code == 403


async def test_halted_trading_book_and_kill_switch_stop_new_lab_money(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": True, "reason": "test"}, "test")
        await s.commit()
    await led.step()
    assert await _book(sf, LAB) is None  # no top-up under the kill switch
    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": False}, "test")
        await s.commit()
    await led.step()
    await led.process_one(await _entry(sf, fid, now=clock()))
    async with sf() as s:
        (await s.get(Book, "trading:crypto")).halted_reason = "drawdown test"
        await s.commit()
    refused = await _entry(sf, fid, sym="ETH/USD", bar=3, now=clock())
    out = await _exit(sf, fid, now=clock())
    await led.process_orders()
    assert (await _order(sf, refused)).status == "rejected" and (await _order(sf, out)).status == "filled"


async def test_lab_loss_cap_stops_entries_until_reset(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    fid = await _finding(sf)
    await led.step()
    async with sf() as s:  # the lab book lost 400 of its 500 (4% of the market's 10,000)
        lab = await s.get(Book, LAB)
        lab.cash -= 400.0
        lab.realized_pnl -= 400.0
        await s.commit()
    await led.step()
    lab = await _book(sf, LAB)
    assert lab.halted_reason and "loss cap" in lab.halted_reason and lab.cash == pytest.approx(100.0)  # no top-up
    oid = await _entry(sf, fid, notional=10.0, now=clock())
    await led.process_one(oid)
    assert (await _order(sf, oid)).status == "rejected"
    async with sf() as s:
        await request_control(s, "trading:crypto", "reset_halt", "user")
        await s.commit()
    await led.apply_controls()
    assert (await _book(sf, LAB)).halted_reason is None


async def test_assign_legacy_to_a_lab_book_is_rejected(cfg, sf, clock):
    led = await _world(cfg, sf, clock)
    async with sf() as s:
        await request_control(s, LAB, "assign_legacy", "user")
        await s.commit()
    await led.step()
    async with sf() as s:
        ctl = (await s.execute(select(BookControl).where(BookControl.book_id == LAB))).scalars().one()
    assert ctl.status == "rejected" and await _book(sf, LAB) is None


async def test_small_account_with_four_findings_records_why_it_waits(cfg, sf, clock):
    n = 400
    start = T0 - n * DAY - (T0 % DAY)
    syms = [f"C{i}/USD" for i in range(8)]
    await _daily(sf, {s: _trend(n, 100 + i, 0.002) for i, s in enumerate(syms)}, start)
    led = await _world(cfg, sf, clock, capital=1_000.0)
    ids = [await _finding(sf, symbols=syms, tool=t) for t in ("ma_crossover", "trend_following", "mean_reversion")]
    ids.append(await _finding(sf, symbols=syms, tool="ma_crossover", state="active", market="crypto", mult=0.25))
    await led.step()
    trader = await _trader(sf, clock)
    await trader.step()
    async with sf() as s:
        assert (await s.execute(select(func.count(PaperOrder.id)).where(PaperOrder.book_id == LAB))).scalar() == 0
        f = await s.get(LabFinding, ids[0])
    # 4 findings at $1,000: 0.25 x 25 x 0.5 = 3.13 for the finding, 0.39 a symbol, below crypto's 0.50
    assert "below the 0.50 minimum" in f.live["waiting"]

"""Real-money executor, Phase 1 (shadow only): acceptance tests from docs/LIVE_TRADING_DESIGN.md, section 9.

No test opens a network connection: the executor uses the in-memory FakeBroker, and the main database is the `sf`
SQLite fixture.
"""

from __future__ import annotations

import random
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from sqlalchemy import func, select

from tests.v2_helpers import ROOT
from trading_ai.api.app import create_app
from trading_ai.api.v2 import V2Context
from trading_ai.core.models import (
    Book,
    BookControl,
    BookPosition,
    BookSnapshot,
    CashMovement,
    Heartbeat,
    LiveHaltRequest,
    LiveViewBook,
    LiveViewOrder,
    PaperFill,
    PaperOrder,
    SystemState,
)
from trading_ai.desk.budget import Budget
from trading_ai.live import MAX_SUPPORTED_STAGE
from trading_ai.live.broker.fake import FakeBroker
from trading_ai.live.cli import confirm, require_terminal
from trading_ai.live.executor import Executor
from trading_ai.live.journal import Journal, JournalError, single_instance
from trading_ai.live.limits import LiveLimits, load_live_limits
from trading_ai.modes.requests import request_control, request_movement
from trading_ai.risk.limits import load_limits

T0 = 1_800_000_000.0
BOOK = "live:trading:crypto"
SRC = "trading:crypto"


def limits_dict(**crypto: Any) -> dict[str, Any]:
    data = yaml.safe_load((ROOT / "config" / "live_limits.yaml").read_text(encoding="utf-8"))
    data["markets"]["crypto"].update({
        "enabled": True, "max_stage": "shadow", "max_allocated": 250, "max_order_notional": 25,
        "max_orders_per_day": 6, "max_buy_notional_per_day": 100, "max_deployed": 250, "max_daily_loss": 15,
        "max_total_loss": 50, "max_consecutive_losses": 4, "max_collar_bps": 30, "max_quote_age_s": 10,
        "max_price_disagreement_bps": 100, "max_proposal_age_s": 120, "max_broker_errors_per_10min": 5,
        "stop_loss_pct": 0.05, "books": {BOOK: {"symbols": ["BTC/USD", "ETH/USD"]}},
    } | crypto)
    return data


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> float:
        return self.t


def make(sf: Any, tmp_path: Path, clock: Clock, data: dict[str, Any] | None = None) -> Executor:
    lim = LiveLimits.model_validate(data if data is not None else limits_dict())
    return Executor(lim, "f" * 64, Journal(tmp_path / "journal.db"), sf, {m: FakeBroker(m) for m in lim.markets},
                    "testcommit", now=clock)


async def seed(sf: Any, equity: float = 10_000.0, status: str = "active", risk_ts: float = T0) -> None:
    """A paper trading book that still holds both symbols (so the level check stays quiet unless a test empties it)."""
    async with sf() as s:
        s.add(BookPosition(book_id=SRC, symbol="BTC/USD", qty=1.0, avg_price=50_000.0, updated_at=T0))
        s.add(BookPosition(book_id=SRC, symbol="ETH/USD", qty=100.0, avg_price=2_000.0, updated_at=T0))
        s.add(Book(id=SRC, mode="trading", market="crypto", currency="USD", status=status, cash=equity,
                   net_contributed=equity, realized_pnl=0.0, fees_paid=0.0, peak_equity=equity, day="",
                   day_start_equity=equity, day_start_contributed=equity, created_at=T0 - 86400, updated_at=T0))
        s.add(BookSnapshot(ts=T0 - 600, book_id=SRC, equity=equity, cash=equity, positions_value=0.0,
                           net_contributed=equity, realized_pnl=0.0, unrealized_pnl=0.0))
        s.add(Heartbeat(service="risk", ts=risk_ts, pid=1, status="ok"))
        await s.commit()


_n = [0]


async def fill(sf: Any, side: str = "buy", qty: Any = 0.02, price: Any = 50_000.0, symbol: str = "BTC/USD",
               book: str = SRC, effect: str | None = "open", purpose: str = "opportunity_buy", ts: float = T0) -> int:
    _n[0] += 1
    async with sf() as s:
        o = PaperOrder(idempotency_key=f"t{_n[0]}", book_id=book, symbol=symbol, side=side, purpose=purpose,
                       created_by="desk", created_at=ts, status="filled")
        s.add(o)
        await s.flush()
        notional = float(qty) * float(price) if isinstance(qty, float) and isinstance(price, float) else 1.0
        f = PaperFill(order_id=o.id, book_id=book, symbol=symbol, side=side, qty=qty, price=price, notional=notional,
                      fee=0.0, slippage_bps=0.0, price_source="test", quote_ts=ts, ts=ts, effect=effect)
        s.add(f)
        await s.commit()
        return int(f.id)


def proposals(ex: Executor) -> list[Any]:
    return list(ex.journal.db.execute("SELECT * FROM proposals ORDER BY id"))


async def started(sf: Any, tmp_path: Path, clock: Clock, **kw: Any) -> Executor:
    await seed(sf, **kw)
    ex = make(sf, tmp_path, clock)
    await ex.step()  # first loop only starts the cursor after the newest existing paper fill
    return ex


async def flat_paper(sf: Any) -> None:
    async with sf() as s:
        await s.execute(BookPosition.__table__.delete())  # type: ignore[attr-defined]
        await s.commit()


# ---------------------------------------------------------------- limits file
def test_template_is_all_off_and_loads() -> None:
    lim, digest = load_live_limits(ROOT / "config" / "live_limits.yaml")
    assert len(digest) == 64
    for ml in lim.markets.values():
        assert ml.enabled is False and ml.max_stage == "off" and ml.adapter is None and not ml.books
        assert ml.max_allocated == 0 and ml.max_order_notional == 0 and ml.max_deployed == 0


@pytest.mark.parametrize("change", [
    {"surprise": 1},                       # unknown key
    {"max_order_notional": -1},            # negative cap
    {"max_stage": True},                   # YAML `on`
    {"currency": "INR"},                   # wrong currency
    {"books": {"live:trading:us": {"symbols": ["US:AAPL"]}}},  # another market's book
    {"max_deployed": 300},                 # above max_allocated
])
def test_limits_refuse_anything_unclear(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        LiveLimits.model_validate(limits_dict(**change))


def test_limits_refuse_missing_key() -> None:
    data = limits_dict()
    del data["markets"]["crypto"]["max_daily_loss"]
    with pytest.raises(ValueError):
        LiveLimits.model_validate(data)


def test_yaml_off_means_off(tmp_path: Path) -> None:
    text = (ROOT / "config" / "live_limits.yaml").read_text(encoding="utf-8").replace('max_stage: "off"', "max_stage: off")
    p = tmp_path / "l.yaml"
    p.write_text(text, encoding="utf-8")
    lim, _ = load_live_limits(p)
    assert all(ml.max_stage == "off" for ml in lim.markets.values())


# ---------------------------------------------------------------- stages
async def test_template_records_nothing(sf: Any, tmp_path: Path) -> None:
    await seed(sf)
    clock = Clock()
    ex = make(sf, tmp_path, clock, yaml.safe_load((ROOT / "config" / "live_limits.yaml").read_text()))
    await ex.step()
    await fill(sf)
    await ex.step()
    assert proposals(ex) == []
    async with sf() as s:
        assert (await s.execute(select(func.count()).select_from(LiveViewBook))).scalar() == 0


async def test_limits_asking_for_more_still_shadow(sf: Any, tmp_path: Path) -> None:
    assert MAX_SUPPORTED_STAGE == "shadow"
    for stage in ("approve", "autonomous"):
        ex = make(sf, tmp_path / stage, Clock(), limits_dict(max_stage=stage))
        assert ex.stage(BOOK) == "shadow"


# ---------------------------------------------------------------- copying paper fills
async def test_one_paper_fill_gives_exactly_one_shadow_order(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await started(sf, tmp_path, clock)
    await fill(sf)
    await ex.step()
    await ex.step()
    rows = proposals(ex)
    assert len(rows) == 1 and rows[0]["state"] == "shadow_logged"
    # 1,000 of a 10,000 paper book is 10%; 10% of the 250 live allocation is 25, which is also the order cap.
    assert Decimal(rows[0]["qty"]) * Decimal(rows[0]["limit_price"]) <= Decimal(25)
    assert Decimal(rows[0]["limit_price"]) == Decimal("50150.00")  # 30 bps collar above the paper price
    # Restart: a new executor on the same journal does not copy it again.
    ex.journal.close()
    ex2 = make(sf, tmp_path, clock)
    await ex2.step()
    assert len(proposals(ex2)) == 1
    # Replaying the same fill (cursor moved back) cannot produce a second order: the client order id is unique.
    ex2.journal.db.execute("UPDATE cursors SET last_fill_id = 0")
    await ex2.step()
    assert len(proposals(ex2)) == 1


async def test_history_is_not_replayed(sf: Any, tmp_path: Path) -> None:
    await seed(sf)
    await fill(sf)  # existed before the book was switched on
    ex = make(sf, tmp_path, Clock())
    await ex.step()
    await ex.step()
    assert proposals(ex) == []


@pytest.mark.parametrize("kw,state", [
    ({"symbol": "SOL/USD"}, "rejected_by_gate"),           # not on the live list
    ({"qty": float("inf")}, "rejected_by_gate"),
    ({"qty": -1.0}, "rejected_by_gate"),
    ({"price": 0.0}, "rejected_by_gate"),
    ({"side": "sell", "effect": "open"}, "not_mirrored"),  # a short sale
    ({"purpose": "lab_entry"}, "not_mirrored"),
])
async def test_forged_or_unusual_fills_are_refused_and_recorded(sf: Any, tmp_path: Path, kw: dict[str, Any],
                                                                state: str) -> None:
    ex = await started(sf, tmp_path, Clock())
    await fill(sf, **kw)
    await ex.step()
    rows = proposals(ex)
    assert len(rows) == 1 and rows[0]["state"] == state
    assert ex.journal.positions(BOOK) == {}


async def test_fill_of_a_live_book_id_is_never_read(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock())
    await fill(sf, book=BOOK)
    await ex.step()
    assert proposals(ex) == []


async def test_stale_entry_is_not_logged(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await started(sf, tmp_path, clock)
    await fill(sf, ts=T0 - 600)
    await ex.step()
    assert proposals(ex)[0]["state"] == "stale"


async def test_no_entries_while_paper_risk_service_is_down(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock(), risk_ts=T0 - 3600)
    await fill(sf)
    await ex.step()
    row = proposals(ex)[0]
    assert row["state"] == "rejected_by_gate" and "risk service" in row["reason"]


async def test_caps_never_exceeded_property(sf: Any, tmp_path: Path) -> None:
    rng = random.Random(7)
    clock = Clock()
    ex = await started(sf, tmp_path, clock, equity=rng.uniform(1_000, 1_000_000))
    for _ in range(40):
        clock.t += 60
        async with sf() as s:
            await s.merge(Heartbeat(service="risk", ts=clock.t, pid=1, status="ok"))
            await s.commit()
        price = rng.uniform(100, 100_000)
        await fill(sf, qty=rng.uniform(0.0001, 50), price=price, symbol=rng.choice(["BTC/USD", "ETH/USD"]),
                   ts=clock.t)
        await ex.step()
    logged = [r for r in proposals(ex) if r["state"] == "shadow_logged"]
    assert logged, "expected some shadow orders"
    for r in logged:
        assert Decimal(r["qty"]) * Decimal(r["limit_price"]) <= Decimal(25)
    buys = [r for r in logged if r["side"] == "buy"]
    assert sum(Decimal(r["notional"]) for r in buys) <= Decimal(100)
    assert len(buys) <= 6
    assert ex.journal.deployed(BOOK) <= Decimal(250)


async def test_exit_copies_the_same_fraction(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await started(sf, tmp_path, clock)
    await fill(sf, qty=0.02)
    await ex.step()
    held = ex.journal.positions(BOOK)["BTC/USD"][0]
    await fill(sf, side="sell", qty=0.01, effect="close", purpose="exit_signal")
    await ex.step()
    sell = proposals(ex)[-1]
    assert sell["state"] == "shadow_logged" and sell["side"] == "sell"
    assert Decimal(sell["qty"]) == (held / 2).quantize(Decimal("0.00000001"), rounding="ROUND_DOWN")
    assert Decimal(sell["limit_price"]) < Decimal(50_000)  # collared below the price for a sale


async def test_level_check_closes_what_paper_no_longer_holds(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock())
    await fill(sf)
    await ex.step()
    await flat_paper(sf)
    await ex.step()  # paper no longer holds BTC: the level check closes the shadow position
    rows = proposals(ex)
    assert [r["side"] for r in rows] == ["buy", "sell"] and rows[1]["leg"].startswith("level:")
    assert ex.journal.positions(BOOK) == {}


async def test_hand_sold_paper_book_never_touches_real_money(sf: Any, tmp_path: Path) -> None:
    """Real and paper money are separate: selling the paper book by hand neither halts nor sells the real copy."""
    ex = await started(sf, tmp_path, Clock())
    await fill(sf)
    await ex.step()
    held = ex.journal.positions(BOOK)
    await flat_paper(sf)
    await fill(sf, side="sell", qty=0.02, effect="close", purpose="exit_flatten")
    await ex.step()
    assert proposals(ex)[-1]["state"] == "not_mirrored"
    assert ex.journal.positions(BOOK) == held  # kept: the level check does not sell what the owner keeps
    assert ex.journal.kept(BOOK) == {sym: q for sym, (q, _c) in held.items()}
    assert not ex.journal.halts_for(BOOK)
    await ex.step()
    assert ex.journal.positions(BOOK) == held
    await fill(sf)  # new paper trades are still copied
    await ex.step()
    assert proposals(ex)[-1]["state"] == "shadow_logged"


async def test_shadow_identity_holds(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock())
    await fill(sf)
    await ex.step()
    await fill(sf, side="sell", qty=0.01, price=55_000.0, effect="close", purpose="exit_signal")
    await ex.step()
    sb = ex.journal.shadow_book(BOOK)
    assert sb is not None
    assert abs(sb["cash"] + ex.journal.deployed(BOOK) - (sb["allocated"] + sb["realized"])) < Decimal("1e-9")
    assert sb["realized"] > 0


# ---------------------------------------------------------------- stop signals
async def test_kill_switch_and_dashboard_halt(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock())
    async with sf() as s:
        s.add(SystemState(key="kill_switch", value={"active": True}, updated_at=T0, updated_by="risk"))
        s.add(LiveHaltRequest(scope=BOOK, requested_by="user", requested_at=T0, status="pending"))
        s.add(LiveHaltRequest(scope="live:bogus", requested_by="user", requested_at=T0, status="pending"))
        await s.commit()
    await ex.step()
    scopes = sorted(h.scope for h in ex.journal.active_halts())
    assert scopes == ["all", BOOK]
    async with sf() as s:
        st = dict((await s.execute(select(LiveHaltRequest.scope, LiveHaltRequest.status))).all())
        assert st == {BOOK: "applied", "live:bogus": "rejected"}
        st_row = await s.get(SystemState, "kill_switch")
        st_row.value = {"active": False}
        await s.commit()
    await fill(sf)
    await ex.step()
    assert proposals(ex)[-1]["state"] == "rejected_by_gate"  # resetting the paper switch does not resume live
    assert ex.journal.clear_halts("all", "test", T0) == 2
    await fill(sf)
    await ex.step()
    assert proposals(ex)[-1]["state"] == "shadow_logged"


async def test_daily_loss_breaker_halts_entries(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock())
    for _ in range(3):
        await fill(sf)
        await ex.step()
    await fill(sf, side="sell", qty=1.0, price=10_000.0, effect="close", purpose="exit_stop")
    await ex.step()
    assert any(h.source == "breaker" for h in ex.journal.halts_for(BOOK))


# ---------------------------------------------------------------- the main database is unchanged
async def test_paper_tables_are_unchanged(sf: Any, tmp_path: Path) -> None:
    ex = await started(sf, tmp_path, Clock())
    await fill(sf)
    tables = (Book, BookPosition, BookSnapshot, PaperFill, PaperOrder, CashMovement, BookControl)

    async def dump() -> list[Any]:
        async with sf() as s:
            return [sorted(map(tuple, (await s.execute(select(t.__table__))).all())) for t in tables]  # type: ignore[attr-defined]

    before = await dump()
    await ex.step()
    await ex.step()
    assert await dump() == before
    async with sf() as s:
        view = (await s.execute(select(LiveViewBook))).scalars().one()
        assert view.id == BOOK and view.stage == "shadow" and view.readiness["ready"] is False
        assert (await s.execute(select(func.count()).select_from(LiveViewOrder))).scalar() == 1


# ---------------------------------------------------------------- journal
def test_journal_is_single_instance(tmp_path: Path) -> None:
    with single_instance(tmp_path / "j.db"):
        with pytest.raises(JournalError):
            with single_instance(tmp_path / "j.db"):
                pass


def test_newer_journal_is_refused(tmp_path: Path) -> None:
    j = Journal(tmp_path / "j.db")
    j.db.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    j.close()
    with pytest.raises(JournalError):
        Journal(tmp_path / "j.db")


# ---------------------------------------------------------------- human-only commands
def test_resume_needs_a_terminal_and_the_phrase() -> None:
    with pytest.raises(SystemExit):
        require_terminal("resume", isatty=lambda: False)
    require_terminal("resume", isatty=lambda: True)
    assert confirm("RESUME all", read=lambda _: "RESUME all") is True
    assert confirm("RESUME all", read=lambda _: "yes") is False


def test_cli_resume_refuses_without_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from trading_ai.live import cli

    monkeypatch.setenv("LIVE_JOURNAL_PATH", str(tmp_path / "j.db"))  # pytest's stdin is not a terminal
    with pytest.raises(SystemExit):
        cli.main(["resume", "all"])


# ---------------------------------------------------------------- paper side refuses live ids
async def test_paper_requests_refuse_live_books(sf: Any) -> None:
    async with sf() as s:
        with pytest.raises(ValueError):
            await request_control(s, BOOK, "enable", "user")
        with pytest.raises(ValueError):
            await request_movement(s, "k", BOOK, "contribution", 100.0, "user")


async def test_paper_ledger_rejects_live_book_rows(cfg: Any, sf: Any) -> None:
    from tests.v2_helpers import Clock as LClock
    from tests.v2_helpers import ledger

    async with sf() as s:
        s.add(BookControl(book_id=BOOK, action="enable", requested_at=T0, requested_by="user", status="pending"))
        s.add(CashMovement(idempotency_key="x", book_id=BOOK, kind="contribution", amount=100.0, status="pending",
                           requested_by="user", requested_at=T0))
        s.add(PaperOrder(idempotency_key="y", book_id=BOOK, symbol="BTC/USD", side="buy", purpose="opportunity_buy",
                         notional=10.0, created_by="desk", created_at=T0, status="pending"))
        await s.commit()
    await ledger(cfg, sf, LClock(T0)).step()
    async with sf() as s:
        assert (await s.execute(select(BookControl.status))).scalar() == "rejected"
        assert (await s.execute(select(CashMovement.status))).scalar() == "rejected"
        assert (await s.execute(select(PaperOrder.status))).scalar() == "rejected"
        assert await s.get(Book, BOOK) is None


# ---------------------------------------------------------------- dashboard
def _app(cfg: Any, sf: Any) -> Any:
    limits, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=limits, limits_hash=digest,
                                       budget_summary=Budget(cfg.desk, sf).summary))


async def test_dashboard_is_read_only_plus_halt_and_sell(cfg: Any, sf: Any, tmp_path: Path) -> None:
    app = _app(cfg, sf)
    h = {"X-Trading-AI": "1"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        empty_view = (await c.get("/api/v2/live")).json()
        assert empty_view["executor"] is None and empty_view["books"] == []
        assert empty_view["setup"] == {"jarvis_token_set": False, "jarvis_live_status": False}
        assert (await c.post("/api/v2/live/halt", json={"scope": "all"})).status_code == 403  # no CSRF header
        assert (await c.post("/api/v2/live/halt", headers=h, json={"scope": "live:x"})).status_code == 422
        assert (await c.post("/api/v2/live/halt", headers=h, json={"scope": "all", "x": 1})).status_code == 422
        r1 = (await c.post("/api/v2/live/halt", headers=h, json={"scope": "all"})).json()
        r2 = (await c.post("/api/v2/live/halt", headers=h, json={"scope": "all"})).json()
        assert r1 == r2 and r1["status"] == "pending"
        ex = await started(sf, tmp_path, Clock())
        await ex.step()
        view = (await c.get("/api/v2/live")).json()
    assert view["executor"]["image_commit"] == "testcommit"
    assert [b["id"] for b in view["books"]] == [BOOK] and view["books"][0]["halted_reason"]
    assert view["halt_requests"][0]["status"] == "applied"
    from trading_ai.api.live_view import build_live_router

    writes = {r.path for r in build_live_router(sf).routes for m in r.methods if m not in ("GET", "HEAD")}
    assert writes == {"/api/v2/live/halt", "/api/v2/live/sell"}  # Sell needs a one-time code (test_live_sell.py)


async def test_setup_says_only_whether_a_jarvis_token_exists(cfg: Any, sf: Any) -> None:
    from trading_ai.api import jarvis_feed
    from trading_ai.core.ops import set_state

    async with sf() as s:
        await set_state(s, jarvis_feed.TOKEN_STATE, {"sha256": jarvis_feed.token_hash("jvr_secret_value"),
                                                     "created_at": 1.0}, "human_cli")
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://testserver") as c:
        r = await c.get("/api/v2/live")
    assert r.json()["setup"] == {"jarvis_token_set": True, "jarvis_live_status": False}
    assert jarvis_feed.token_hash("jvr_secret_value") not in r.text and "jvr_" not in r.text
    async with sf() as s:  # a revoked token (blank hash) reads as not set
        await set_state(s, jarvis_feed.TOKEN_STATE, {"sha256": "", "created_at": 2.0}, "human_cli")
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://testserver") as c:
        assert (await c.get("/api/v2/live")).json()["setup"] == {"jarvis_token_set": False, "jarvis_live_status": False}
    on = cfg.model_copy(update={"jarvis_feed": cfg.jarvis_feed.model_copy(update={"live_status": True})})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(on, sf)), base_url="http://testserver") as c:
        assert (await c.get("/api/v2/live")).json()["setup"]["jarvis_live_status"] is True

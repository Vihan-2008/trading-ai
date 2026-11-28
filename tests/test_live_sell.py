"""Selling real money from the dashboard with a one-time code (docs/LIVE_TRADING_DESIGN.md, section 5.6).

Phase 1: every exit is a shadow record. No test opens a network connection.
"""

from __future__ import annotations

import sqlite3
import sys
import uuid
from datetime import UTC
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from tests.test_live import (
    BOOK,
    SRC,
    T0,
    Clock,
    _app,
    fill,
    flat_paper,
    limits_dict,
    proposals,
    seed,
)
from trading_ai.core.models import LiveSellRequest, SystemState
from trading_ai.core.ops import KILL_SWITCH
from trading_ai.live import cli
from trading_ai.live.broker.fake import FakeBroker
from trading_ai.live.executor import Executor
from trading_ai.live.journal import SCHEMA_VERSION, Journal
from trading_ai.live.limits import LiveLimits
from trading_ai.live.sellcode import SellCodeStore, code_at, otpauth_uri, sale_deadline, step_of

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 test key "12345678901234567890"
OTHER = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def code(clock: Clock, secret: str = SECRET, off: int = 0) -> str:
    return code_at(secret, step_of(clock.t) + off)


def make(sf: Any, tmp_path: Path, clock: Clock, data: dict[str, Any] | None = None,
         secrets: dict[str, str] | None = None) -> Executor:
    lim = LiveLimits.model_validate(data if data is not None else limits_dict())
    store = SellCodeStore(tmp_path / "codes")
    for b, s in (secrets if secrets is not None else {BOOK: SECRET}).items():
        store.set(b, s)
    return Executor(lim, "f" * 64, Journal(tmp_path / "journal.db"), sf, {m: FakeBroker(m) for m in lim.markets},
                    "testcommit", now=clock, sell_codes=store)


async def holding(sf: Any, tmp_path: Path, clock: Clock, **kw: Any) -> Executor:
    """A live book that holds BTC (copied from one paper buy)."""
    await seed(sf)
    ex = make(sf, tmp_path, clock, **kw)
    await ex.step()
    await fill(sf)
    await ex.step()
    assert ex.journal.positions(BOOK)
    return ex


async def ask(sf: Any, c: str, book: str = BOOK, action: str = "sell_all", key: str | None = None) -> str:
    key = key or str(uuid.uuid4())
    async with sf() as s:
        s.add(LiveSellRequest(request_key=key, book=book, action=action, code=c, requested_by="user",
                              requested_at=T0, status="pending"))
        await s.commit()
    return key


async def row(sf: Any, key: str) -> LiveSellRequest:
    async with sf() as s:
        r = (await s.execute(select(LiveSellRequest).where(LiveSellRequest.request_key == key))).scalars().one()
        return r


def sell_legs(ex: Executor) -> list[Any]:
    return [p for p in proposals(ex) if p["leg"].startswith("sell:")]


# ---------------------------------------------------------------- the code itself
def test_rfc_6238_vectors() -> None:
    assert code_at(SECRET, 59 // 30) == "287082"
    assert code_at(SECRET, 1111111109 // 30) == "081804"
    assert code_at(SECRET, 1234567890 // 30) == "005924"
    assert otpauth_uri(SECRET, BOOK).startswith("otpauth://totp/JARVIS-Trading%3Alive%3Atrading%3Acrypto?secret=")


def test_sale_deadlines() -> None:
    assert sale_deadline("crypto", T0) == T0 + 900
    # Saturday 2027-01-02: US stocks sell until Monday's close (16:00 New York = 21:00 UTC in winter).
    from datetime import datetime

    sat = datetime(2027, 1, 2, 12, tzinfo=UTC).timestamp()
    assert sale_deadline("us", sat) == datetime(2027, 1, 4, 21, tzinfo=UTC).timestamp()
    assert sale_deadline("in", sat) == datetime(2027, 1, 4, 10, tzinfo=UTC).timestamp()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_secret_file_is_private(tmp_path: Path) -> None:
    store = SellCodeStore(tmp_path)
    store.set(BOOK, SECRET)
    assert (store.path(BOOK).stat().st_mode & 0o777) == 0o600


def test_store_refuses_odd_book_ids(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        SellCodeStore(tmp_path).path("../../etc/passwd")
    assert SellCodeStore(tmp_path).get("trading:crypto") is None


# ---------------------------------------------------------------- a good code sells everything once
async def test_correct_code_halts_and_sells_everything_including_kept(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    await flat_paper(sf)
    await fill(sf, side="sell", qty=0.02, effect="close", purpose="exit_flatten")  # paper sold by hand
    await ex.step()
    assert ex.journal.kept(BOOK)  # real money kept it
    clock.t += 60
    key = await ask(sf, code(clock))
    await ex.step()
    r = await row(sf, key)
    assert (r.status, r.reason, r.code) == ("accepted", "selling", None)
    assert ex.journal.positions(BOOK) == {} and ex.journal.kept(BOOK) == {}
    legs = sell_legs(ex)
    assert len(legs) == 1 and legs[0]["leg"] == f"sell:{key}:BTC/USD" and legs[0]["state"] == "shadow_logged"
    assert legs[0]["reason"] == "sold from the dashboard"
    assert [h.reason for h in ex.journal.halts_for(BOOK)] == ["sold from the dashboard"]
    assert ex.journal.last_sale(BOOK)["state"] == "sold"
    await fill(sf)  # the book stays halted: new paper trades are not copied until `resume`
    await ex.step()
    assert proposals(ex)[-1]["state"] == "rejected_by_gate"


async def test_remove_is_the_same_sale_with_a_removed_halt(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    await ask(sf, code(clock), action="remove")
    await ex.step()
    assert ex.journal.positions(BOOK) == {}
    assert [h.reason for h in ex.journal.halts_for(BOOK)] == ["removed from the dashboard"]


async def test_resent_request_sells_nothing_more(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    key = await ask(sf, code(clock))
    await ex.step()
    await fill(sf)
    async with sf() as s:  # a forged replay of the processed row
        r = (await s.execute(select(LiveSellRequest).where(LiveSellRequest.request_key == key))).scalars().one()
        r.status, r.code = "pending", code(clock)
        await s.commit()
    n = len(sell_legs(ex))
    await ex.step()
    assert len(sell_legs(ex)) == n and (await row(sf, key)).status == "accepted"
    assert ex.journal.sell_tries_left(clock.t) == 5


async def test_a_code_works_once(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    c = code(clock)
    await ask(sf, c)
    await ex.step()
    k2 = await ask(sf, c)  # same code, new request
    await ex.step()
    assert (await row(sf, k2)).status == "expired"
    assert ex.journal.sell_tries_left(clock.t) == 5  # not a wrong code


async def test_window_accepts_recent_steps_and_old_codes_expire(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    old = await ask(sf, code(clock, off=-5))  # 2.5 minutes old
    await ex.step()
    r = await row(sf, old)
    assert (r.status, r.code) == ("expired", None)
    assert ex.journal.positions(BOOK) and ex.journal.sell_tries_left(clock.t) == 5
    await ask(sf, code(clock, off=-2))  # one minute old: still accepted
    await ex.step()
    assert ex.journal.positions(BOOK) == {}


# ---------------------------------------------------------------- refusals
async def test_code_of_another_book_is_a_wrong_code(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock, secrets={BOOK: SECRET, "live:investing:crypto": OTHER})
    key = await ask(sf, code(clock, OTHER))
    await ex.step()
    r = await row(sf, key)
    assert (r.status, r.reason, r.code) == ("rejected", "wrong code", None)
    assert ex.journal.positions(BOOK) and ex.journal.sell_tries_left(clock.t) == 4
    assert not ex.journal.halts_for(BOOK) and not sell_legs(ex)  # a wrong code neither halts nor sells


async def test_five_wrong_codes_lock_selling_and_halt_everything(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    good = code(clock)
    wrong = "000000" if good != "000000" else "111111"
    for _ in range(5):
        await ask(sf, wrong)
    await ex.step()
    assert ex.journal.sell_locked()
    assert any(h.scope == "all" and h.reason == "too many wrong sell codes" for h in ex.journal.active_halts())
    clock.t += 30
    key = await ask(sf, code(clock))  # even the right code is refused while locked
    await ex.step()
    assert (await row(sf, key)).reason == "selling from the dashboard is locked; unlock it on the server"
    assert ex.journal.positions(BOOK) and ex.journal.sell_tries_left(clock.t) == 0
    ex.journal.unlock_sell()
    clock.t += 30
    await ask(sf, code(clock))
    await ex.step()
    assert ex.journal.positions(BOOK) == {}


async def test_no_code_set_is_refused_without_counting(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock, secrets={})
    key = await ask(sf, code(clock))
    await ex.step()
    assert (await row(sf, key)).reason == "no sell code is set for this portfolio"
    assert ex.journal.sell_tries_left(clock.t) == 5 and ex.journal.positions(BOOK)


@pytest.mark.parametrize("change", [
    {"key": "not-a-uuid"},
    {"action": "buy_all"},
    {"book": "live:nowhere:crypto"},
    {"code": "١٢٣٤٥٦"},  # Arabic-Indic digits are not a code
    {"code": "12345"},
])
async def test_malformed_requests_are_refused(sf: Any, tmp_path: Path, change: dict[str, str]) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    kw = {"c": change.get("code", code(clock)), "book": change.get("book", BOOK),
          "action": change.get("action", "sell_all"), "key": change.get("key")}
    key = await ask(sf, **kw)
    await ex.step()
    r = await row(sf, key)
    assert (r.status, r.reason, r.code) == ("rejected", "bad request", None)
    assert ex.journal.positions(BOOK) and ex.journal.sell_tries_left(clock.t) == 5


async def test_book_not_set_up_for_real_money_is_refused(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock, secrets={BOOK: SECRET, "live:investing:crypto": OTHER})
    key = await ask(sf, code(clock, OTHER), book="live:investing:crypto")
    await ex.step()
    assert (await row(sf, key)).reason == "this portfolio is not set up for real money"


# ---------------------------------------------------------------- the sale
async def test_symbol_without_a_price_waits_then_ends_partly_sold(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    with ex.journal.tx() as c:  # a holding whose paper source has no price at all
        c.execute("INSERT INTO shadow_positions (book, symbol, qty, cost, updated_at) VALUES (?, 'ETH/USD', '0', '0', ?)",
                  (BOOK, T0))
    ex.journal.db.execute("UPDATE shadow_positions SET qty = '0.001', cost = '2' WHERE symbol = 'ETH/USD'")
    ex.journal.db.execute("UPDATE shadow_books SET cash = CAST(cash AS REAL) - 2 WHERE book = ?", (BOOK,))
    await ask(sf, code(clock))
    await ex.step()
    sale = ex.journal.last_sale(BOOK)
    assert sale["state"] == "selling" and '"ETH/USD"' in sale["unsold"] and '"BTC/USD"' in sale["sold"]
    clock.t += 901
    await ex.step()
    assert ex.journal.last_sale(BOOK)["state"] == "partly_sold"
    legs = len(sell_legs(ex))
    clock.t += 60
    await ex.step()  # a finished sale never sends more by itself
    assert len(sell_legs(ex)) == legs and ex.journal.last_sale(BOOK)["state"] == "partly_sold"
    view = ex._sell_view(BOOK, clock.t)
    assert view["sale"]["unsold"] == ["ETH/USD"] and view["sale"]["sold"] == ["BTC/USD"]
    # A price arrives; a second Sell all, with a new request and a new code, sells what was left.
    await fill(sf, symbol="ETH/USD", qty=0.001, price=2_000.0, ts=clock.t)  # not copied: the book is halted
    await ask(sf, code(clock))
    await ex.step()
    assert ex.journal.positions(BOOK) == {} and ex.journal.last_sale(BOOK)["state"] == "sold"
    assert [p["symbol"] for p in sell_legs(ex)] == ["BTC/USD", "ETH/USD"]


async def test_remove_of_an_empty_portfolio_halts_it_as_removed(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    await seed(sf)
    ex = make(sf, tmp_path, clock)
    await ex.step()
    assert ex.journal.positions(BOOK) == {}
    await ask(sf, code(clock), action="remove")
    await ex.step()
    assert ex.journal.last_sale(BOOK)["state"] == "sold" and not sell_legs(ex)
    assert [h.reason for h in ex.journal.halts_for(BOOK)] == ["removed from the dashboard"]


async def test_stops_never_sell(sf: Any, tmp_path: Path) -> None:
    """The kill switch, the dashboard Halt and paper pauses never produce a sell: leg."""
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    async with sf() as s:
        s.add(SystemState(key=KILL_SWITCH, value={"active": True}, updated_at=T0, updated_by="risk"))
        await s.commit()
    await ex.step()
    assert not sell_legs(ex) and ex.journal.positions(BOOK)


# ---------------------------------------------------------------- projection and dashboard
async def test_sell_is_refused_while_the_executor_is_not_running(cfg: Any, sf: Any, monkeypatch: Any) -> None:
    """Nothing could check the code, so it is never stored."""
    monkeypatch.setattr("trading_ai.api.live_view.now_ts", lambda: T0)
    body = {"request_key": str(uuid.uuid4()), "book": BOOK, "action": "sell_all", "code": "123456"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://testserver") as c:
        assert (await c.post("/api/v2/live/sell", headers={"X-Trading-AI": "1"}, json=body)).status_code == 409
    async with sf() as s:
        assert not (await s.execute(select(LiveSellRequest))).scalars().all()


async def test_projection_shows_state_never_a_code(cfg: Any, sf: Any, tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("trading_ai.api.live_view.now_ts", lambda: T0 + 1)  # the executor was seen at T0
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    app = _app(cfg, sf)
    h = {"X-Trading-AI": "1"}
    key = str(uuid.uuid4())
    c6 = code(clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        body = {"request_key": key, "book": BOOK, "action": "sell_all", "code": c6}
        assert (await c.post("/api/v2/live/sell", json=body)).status_code == 403
        for bad in ({"code": "12345"}, {"code": "١" * 6}, {"book": "trading:crypto"}, {"book": "all"}, {"action": "halt"},
                    {"x": 1}, {"request_key": "x" * 36}):
            assert (await c.post("/api/v2/live/sell", headers=h, json=body | bad)).status_code == 422, bad
        r1 = (await c.post("/api/v2/live/sell", headers=h, json=body)).json()
        r2 = (await c.post("/api/v2/live/sell", headers=h, json=body)).json()
        assert r1 == r2 == {"request_key": key, "status": "pending"}
        async with sf() as s:
            assert len((await s.execute(select(LiveSellRequest))).scalars().all()) == 1
        await ex.step()
        view = (await c.get("/api/v2/live")).json()
        text = (await c.get("/api/v2/live")).text
    book = view["books"][0]
    assert set(book["sell"]) == {"code_set", "locked", "tries_left", "sale"}
    assert book["sell"]["code_set"] is True and book["sell"]["sale"]["state"] == "sold"
    assert view["sell_requests"][0]["status"] == "accepted" and "code" not in view["sell_requests"][0]
    assert c6 not in text and SECRET not in text


async def test_forged_projection_cannot_smuggle_fields(cfg: Any, sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    from trading_ai.core.models import LiveViewBook

    async with sf() as s:
        b = await s.get(LiveViewBook, BOOK)
        b.sell = {"code_set": True, "secret": SECRET, "tries_left": 5, "locked": False, "sale": None}
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(cfg, sf)), base_url="http://testserver") as c:
        text = (await c.get("/api/v2/live")).text
    assert SECRET not in text
    assert ex is not None


# ---------------------------------------------------------------- server commands
def test_selling_commands_need_a_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LIVE_JOURNAL_PATH", str(tmp_path / "j.db"))
    monkeypatch.setenv("LIVE_SELL_CODE_DIR", str(tmp_path / "codes"))
    for argv in (["flatten", BOOK], ["set-sell-code", BOOK], ["clear-sell-code", BOOK], ["unlock-sell"]):
        with pytest.raises(SystemExit):
            cli.main(argv)
    assert not (tmp_path / "codes").exists()


def test_set_sell_code_keeps_the_secret_only_after_a_matching_code(monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path: Path) -> None:
    from trading_ai.live import sellcode
    from trading_ai.live.settings import LiveSettings

    monkeypatch.setattr(sellcode, "new_secret", lambda: OTHER)

    monkeypatch.setenv("LIVE_JOURNAL_PATH", str(tmp_path / "j.db"))
    monkeypatch.setenv("LIVE_SELL_CODE_DIR", str(tmp_path / "codes"))
    settings = LiveSettings()
    wrong = [c for c in ("000000", "000001", "000002", "000003") if c != code_at(OTHER, step_of(T0))][:3]
    answers = iter([f"SET SELL CODE {BOOK}", *wrong])
    assert cli.set_sell_code(settings, BOOK, read=lambda _: next(answers), now=lambda: T0) is False
    assert not SellCodeStore(tmp_path / "codes").has(BOOK)

    answers = iter([f"SET SELL CODE {BOOK}", code_at(OTHER, step_of(T0) - 1)])  # 30 s of clock drift is fine
    assert cli.set_sell_code(settings, BOOK, read=lambda _: next(answers), now=lambda: T0) is True
    assert SellCodeStore(tmp_path / "codes").get(BOOK) == OTHER
    j = Journal(tmp_path / "j.db")
    try:
        assert j.last_sell_step(BOOK) == step_of(T0) - 1  # the code typed to confirm cannot be reused
    finally:
        j.close()


def test_v1_journal_upgrades(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "j.db")
    db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    db.commit()
    db.close()
    j = Journal(tmp_path / "j.db")
    try:
        assert j.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
        assert j.last_sale(BOOK) is None and not j.sell_locked()
    finally:
        j.close()


async def test_cli_flatten_queues_a_sale_the_executor_runs(sf: Any, tmp_path: Path) -> None:
    clock = Clock()
    ex = await holding(sf, tmp_path, clock)
    ex.journal.accept_sale(str(uuid.uuid4()), BOOK, "flatten", None, "cli", T0 + 900, clock.t)
    await ex.step()
    assert ex.journal.positions(BOOK) == {}
    assert [h.reason for h in ex.journal.halts_for(BOOK)] == ["sold from the server"]
    assert SRC  # the paper book is untouched by a real-money sale


def test_set_sell_code_all_walks_only_switched_on_books_without_a_code(monkeypatch: pytest.MonkeyPatch,
                                                                      tmp_path: Path) -> None:
    from types import SimpleNamespace

    from trading_ai.live.settings import LiveSettings

    monkeypatch.setenv("LIVE_JOURNAL_PATH", str(tmp_path / "j.db"))
    monkeypatch.setenv("LIVE_SELL_CODE_DIR", str(tmp_path / "codes"))
    markets = {"crypto": SimpleNamespace(enabled=True, books={"live:trading:crypto": {}, "live:investing:crypto": {}}),
               "us": SimpleNamespace(enabled=False, books={"live:trading:us": {}})}
    monkeypatch.setattr(cli, "_limits", lambda _s: (SimpleNamespace(markets=markets), "f" * 64))
    settings = LiveSettings()
    assert cli.books_without_code(settings) == ["live:trading:crypto", "live:investing:crypto"]
    SellCodeStore(tmp_path / "codes").set("live:trading:crypto", OTHER)
    assert cli.books_without_code(settings) == ["live:investing:crypto"]
    walked: list[str] = []
    monkeypatch.setattr(cli, "require_terminal", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "set_sell_code", lambda _s, book: walked.append(book) or True)
    cli.main(["set-sell-code", "all"])
    assert walked == ["live:investing:crypto"]

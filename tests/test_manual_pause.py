"""A manual TRADING_PAUSED stops new entries but keeps exits, and only a human clears it.

These tests pin the behaviour the proposed churn stop relies on (nothing here applies it to the server):
  * reduce-only: a pause blocks any increase in a position, but sells and full exits still go through;
  * protective exits (stop-loss, take-profit) are computed regardless of the pause;
  * the supervisor never overwrites a manual pause and never clears it when its own condition clears;
  * `trading-ai kill-switch resume-trading` clears it without touching peak equity (no re-baseline).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import ROOT
from trading_ai.core.db import SessionFactory
from trading_ai.core.ops import TRADING_PAUSED, get_state, set_state
from trading_ai.risk.engine import Intent, MarketView, PortfolioView, RiskEngine, protective_exits
from trading_ai.risk.limits import load_limits

LIMITS = load_limits(ROOT / "config" / "risk_limits.yaml")[0]
SYM = "BTC/USD"
MANUAL = {"active": True, "reason": "manual: churn review", "kind": "manual", "ts": 1.0}


def _market(mid: float = 50_000.0) -> MarketView:
    return MarketView(SYM, mid - 5, mid + 5, mid, 1.0)


def _pf(qty: float = 0.0, paused: bool = True, avg: float = 50_000.0, price: float = 50_000.0) -> PortfolioView:
    cash = 10_000.0 - qty * avg
    return PortfolioView(cash=cash, positions={SYM: qty} if qty else {}, prices={SYM: price},
                         peak_equity=10_000.0, day_start_equity=10_000.0, orders_last_hour=0,
                         trading_paused=paused, avg_prices={SYM: avg} if qty else {})


def test_paused_blocks_a_new_entry() -> None:
    d = RiskEngine(LIMITS).evaluate(Intent(SYM, 0.2), _pf(qty=0.0), _market())
    assert d.side != "buy" and d.outcome == "noop"
    assert any("reduce-only" in r or "trading paused" in r for r in d.reasons)


def test_paused_blocks_adding_to_a_position() -> None:
    d = RiskEngine(LIMITS).evaluate(Intent(SYM, 0.25), _pf(qty=0.02), _market())  # 10% held, asks for 25%
    assert d.side != "buy"


def test_paused_still_allows_reducing_and_fully_exiting() -> None:
    held = _pf(qty=0.04)  # 20% of equity
    partial = RiskEngine(LIMITS).evaluate(Intent(SYM, 0.1), held, _market())
    full = RiskEngine(LIMITS).evaluate(Intent(SYM, 0.0), held, _market())
    assert partial.side == "sell" and full.side == "sell"


@pytest.mark.parametrize(("price", "reason"), [(47_000.0, "stop"), (56_000.0, "take")])
def test_protective_exits_are_found_while_paused(price: float, reason: str) -> None:
    exits = protective_exits(_pf(qty=0.04, price=price), LIMITS)
    assert exits and reason in exits[0].reason


def _settings() -> SimpleNamespace:
    return SimpleNamespace(alert_webhook_url=None, telegram_bot_token=None, telegram_chat_id=None,
                           orchestrator_database_url=None, pipeline_db_path=None)


async def test_supervisor_never_overwrites_or_clears_a_manual_pause(sf: SessionFactory) -> None:
    from trading_ai.core.config import load_app_config
    from trading_ai.supervisor.service import Supervisor

    async with sf() as s:
        await set_state(s, TRADING_PAUSED, dict(MANUAL), "human_cli")
        await s.commit()
    sup = Supervisor(_settings(), load_app_config(ROOT / "config" / "app.yaml"), sf, services=[])  # type: ignore[arg-type]
    await sup._pause("market data stale (200s old)", "stale_market_data")  # an outage during the manual pause
    await sup._unpause_if("stale_market_data")  # the outage clears
    await sup._unpause_if("error_rate")
    async with sf() as s:
        state = await get_state(s, TRADING_PAUSED)
    assert state is not None and state["active"] is True and state["kind"] == "manual"


async def test_resume_trading_clears_the_pause_without_rebaselining(tmp_path: Path) -> None:
    from sqlalchemy import select

    from trading_ai.cli import _kill_switch
    from trading_ai.core.db import init_db, make_engine, make_session_factory
    from trading_ai.core.models import Account

    url = f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}"
    engine = make_engine(url)
    await init_db(engine)
    sf = make_session_factory(engine)
    async with sf() as s:
        s.add(Account(id=1, cash=5000.0, starting_cash=10000.0, peak_equity=10000.0, day="2026-11-09",
                      day_start_equity=9800.0, updated_at=0.0))
        await set_state(s, TRADING_PAUSED, dict(MANUAL), "human_cli")
        await s.commit()
    await _kill_switch(SimpleNamespace(database_url=url), "resume-trading")  # type: ignore[arg-type]
    async with sf() as s:
        state = await get_state(s, TRADING_PAUSED)
        acct = (await s.execute(select(Account))).scalar_one()
    await engine.dispose()
    assert state is not None and state["active"] is False and state["resumed_by"] == "human_cli"
    assert acct.peak_equity == 10000.0 and acct.day_start_equity == 9800.0  # untouched

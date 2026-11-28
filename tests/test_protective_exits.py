"""Stop-loss / take-profit: pure triggers, engine treatment, and end-to-end paper execution."""

from __future__ import annotations

from sqlalchemy import select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import FillRow, MarketSnapshot, OrderIntent, Position
from trading_ai.core.timeutil import now_ts
from trading_ai.risk.engine import Intent, MarketView, PortfolioView, RiskEngine, protective_exits
from trading_ai.risk.limits import RiskLimits
from trading_ai.risk.service import RiskService

SYM = "BTC/USD"


def _pf(price: float, avg: float, qty: float = 0.1, **kw: object) -> PortfolioView:
    base: dict[str, object] = dict(
        cash=5_000.0,
        positions={SYM: qty},
        prices={SYM: price},
        peak_equity=20_000.0,
        day_start_equity=20_000.0,
        orders_last_hour=0,
        avg_prices={SYM: avg},
    )
    base.update(kw)
    return PortfolioView(**base)  # type: ignore[arg-type]


def _market(mid: float) -> MarketView:
    return MarketView(SYM, mid - 5, mid + 5, mid, 1.0)


# --- pure triggers -------------------------------------------------------------


def test_stop_loss_triggers_at_configured_drop(limits: RiskLimits) -> None:
    # limits: stop_loss_pct = 5%. 5% below 50_000 is 47_500.
    hits = protective_exits(_pf(price=47_500.0, avg=50_000.0), limits)
    assert [h.reason for h in hits] == ["stop_loss"]


def test_no_trigger_just_inside_stop(limits: RiskLimits) -> None:
    assert protective_exits(_pf(price=47_600.0, avg=50_000.0), limits) == []


def test_take_profit_triggers_at_configured_gain(limits: RiskLimits) -> None:
    # take_profit_pct = 10%. 10% above 50_000 is 55_000.
    hits = protective_exits(_pf(price=55_000.0, avg=50_000.0), limits)
    assert [h.reason for h in hits] == ["take_profit"]


def test_no_trigger_just_inside_take_profit(limits: RiskLimits) -> None:
    assert protective_exits(_pf(price=54_900.0, avg=50_000.0), limits) == []


def test_ignores_positions_without_cost_basis(limits: RiskLimits) -> None:
    assert protective_exits(_pf(price=1.0, avg=0.0), limits) == []


# --- engine treatment: exits are never blocked by the risk-increasing controls ----


def test_full_exit_approved_even_when_kill_switch_and_paused(limits: RiskLimits) -> None:
    pf = _pf(price=47_000.0, avg=50_000.0, kill_switch=True, trading_paused=True)
    d = RiskEngine(limits).evaluate(Intent(SYM, 0.0), pf, _market(47_000.0))
    assert d.outcome in ("approved", "resized")
    assert d.side == "sell"
    assert d.quantity == 0.1


def test_full_exit_not_throttled_by_order_rate(limits: RiskLimits) -> None:
    pf = _pf(price=47_000.0, avg=50_000.0, orders_last_hour=limits.max_orders_per_hour)
    d = RiskEngine(limits).evaluate(Intent(SYM, 0.0), pf, _market(47_000.0))
    assert d.side == "sell"


# --- end to end against a temporary database -----------------------------------


async def test_stop_loss_creates_one_intent_and_closes_position(
    sf: SessionFactory, cfg: AppConfig, limits: RiskLimits
) -> None:
    now = now_ts()
    async with sf() as s:
        s.add(
            MarketSnapshot(
                symbol=SYM,
                ts=now,
                bid=44_995.0,
                ask=45_005.0,
                last=45_000.0,
                bids=[[44_995.0, 5.0]],
                asks=[[45_005.0, 5.0]],
            )
        )
        s.add(Position(symbol=SYM, qty=0.1, avg_price=50_000.0, realized_pnl=0.0, updated_at=now))
        await s.commit()

    svc = RiskService(cfg, sf, limits, "test-hash")

    assert await svc.enqueue_protective_exits() == 1
    # A second pass must not duplicate the pending exit.
    assert await svc.enqueue_protective_exits() == 0

    async with sf() as s:
        intents = list((await s.execute(select(OrderIntent))).scalars())
        assert len(intents) == 1
        assert intents[0].target_weight == 0.0
        assert intents[0].reason is not None
        assert intents[0].reason["trigger"] == "stop_loss"

    assert await svc.process_pending() == 1

    async with sf() as s:
        pos = await s.get(Position, SYM)
        assert pos is not None and pos.qty == 0.0
        fills = list((await s.execute(select(FillRow))).scalars())
        assert len(fills) == 1 and fills[0].side == "sell"
        assert fills[0].realized_pnl < 0  # sold below cost basis

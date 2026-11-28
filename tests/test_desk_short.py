"""Paper short selling on the desk: mirrored setups, short entry plans, mirrored fallbacks, rules-mode entry."""

from __future__ import annotations

import time

import numpy as np
import pytest
from sqlalchemy import select

from tests.desk_fixtures import seed_pullback
from tests.v2_helpers import ROOT, Clock, ledger, set_crypto, setup_books, trading_cfg
from trading_ai.core.models import (
    BookPosition,
    Candle,
    Decision,
    PaperFill,
    PaperOrder,
    ProtectiveOrder,
)
from trading_ai.core.ops import set_state
from trading_ai.desk.budget import Budget
from trading_ai.desk.caller import ModelCaller
from trading_ai.desk.runner import (
    PROVIDER_STATE,
    Desk,
    _chart_fallback,
    _skeptic_fallback,
    _strategist_fallback,
)
from trading_ai.desk.scheduler import Scheduler
from trading_ai.markets.fees import load_fee_schedules
from trading_ai.modes.config import short_limits
from trading_ai.modes.trading import plan_entry
from trading_ai.pipeline.scout_chart import Candles, chart
from trading_ai.risk.limits import (
    MarketLimits,
    RiskLimits,
    ShortLimits,
    load_limits,
    order_bounds_dict,
)

SYM = "BTC/USD"
BOOK = "trading:crypto"
SHORTS = {"max_short_exposure_pct": 0.25, "max_short_position_pct": 0.10, "borrow_bps_per_year": 4400.0,
          "open_fee_bps": 2.0}


def _limits(shorts: bool) -> RiskLimits:
    lim = load_limits(ROOT / "config" / "risk_limits.yaml")[0]
    if not shorts:
        return lim
    m = lim.market("crypto")
    markets = dict(lim.markets) | {"crypto": MarketLimits(**(m.model_dump() | {"short": ShortLimits(
        enabled=True, borrow_bps_per_year=4400.0, open_fee_bps=2.0)}))}
    return lim.model_copy(update={"markets": markets})


async def _candles(sf) -> Candles:
    async with sf() as s:
        rows = list((await s.execute(select(Candle).where(Candle.symbol == SYM).order_by(Candle.ts))).scalars())

    def col(name: str) -> np.ndarray:
        return np.array([getattr(r, name) for r in rows], dtype=float)

    return Candles(col("ts"), col("open"), col("high"), col("low"), col("close"), col("volume"))


# --------------------------------------------------------------------------- setups
async def test_mirrored_pullback_is_a_short_setup_only_when_allowed(sf):
    await seed_pullback(sf, SYM, time.time(), down=True)
    c = await _candles(sf)
    assert isinstance(chart(SYM, c), str)  # long-only: nothing to do in a downtrend
    s = chart(SYM, c, allow_short=True)
    assert not isinstance(s, str) and s.name == "trend_pullback" and s.direction == "short"


async def test_long_setup_still_wins_when_shorts_are_allowed(sf):
    await seed_pullback(sf, SYM, time.time())
    s = chart(SYM, await _candles(sf), allow_short=True)
    assert not isinstance(s, str) and s.direction == "long"


# --------------------------------------------------------------------------- plan
def _plan(cost_ratio: float = 0.0, **kw):
    args = dict(equity=10_000.0, cash=10_000.0, price=100.0, atr=2.0, gross_exposure=0.0, open_positions=0,
                max_order_hard=5_000.0, fee_rate=0.001)
    args.update(kw)
    return plan_entry(trading_cfg([SYM], min_reward_cost_ratio=cost_ratio), **args)


def test_short_plan_puts_stop_above_and_target_below():
    p = _plan(direction="short", short=SHORTS)
    assert p.ok and p.direction == "short"
    assert p.target < p.entry < p.stop
    long = _plan()
    assert p.stop - p.entry == pytest.approx(long.entry - long.stop)


def test_short_plan_needs_market_limits_and_respects_short_caps():
    assert not _plan(direction="short", short=None).ok
    capped = _plan(direction="short", short=dict(SHORTS, max_short_position_pct=0.01))
    assert capped.ok and capped.binding == "max_short_position_pct" and capped.notional <= 100.0 + 1e-6
    full = _plan(direction="short", short=SHORTS, short_exposure=2_500.0)  # the 25% short cap is used up
    assert not full.ok or full.notional <= 1e-6


def test_borrowing_raises_the_cost_hurdle_for_a_short():
    # a 0.8% target clears 3x the 0.2% round trip for a long, but not once 48 h of borrowing at 44%/yr is added
    assert _plan(3.0, atr=0.2).ok
    assert _plan(3.0, atr=0.2, direction="short", short=dict(SHORTS, borrow_bps_per_year=0.0, open_fee_bps=0.0)).ok
    dear = _plan(3.0, atr=0.2, direction="short", short=SHORTS)
    assert not dear.ok and dear.binding == "cost_gate" and "borrowing" in dear.reason


def test_short_limits_read_from_plain_data():
    assert short_limits(order_bounds_dict(_limits(False)), "crypto") is None
    s = short_limits(order_bounds_dict(_limits(True)), "crypto")
    assert s and s["borrow_bps_per_year"] == 4400.0


# --------------------------------------------------------------------------- fallbacks
IND = {"ind:ema20": 95.0, "ind:ema50": 100.0, "ind:rsi14": 52.0, "ind:last_close": 96.0}


def test_mirrored_fallbacks():
    ch = _chart_fallback(IND, "1h", 99.0, "short")
    assert ch["bias"] == "bearish" and "above" in ch["invalidation"]
    assert _strategist_fallback(ch, None, rules=True, direction="short")["action"] == "act"
    assert _strategist_fallback(ch, None, rules=True)["action"] == "skip"  # a long needs a bullish chart
    good_news = {"items": [{"id": 1, "material": True, "stance": "positive", "title": "upgrade"}]}
    assert _strategist_fallback(ch, good_news, rules=True, direction="short")["action"] == "skip"
    assert _chart_fallback(dict(IND, **{"ind:rsi14": 25.0}), "1h", 99.0, "short")["bias"] == "neutral"
    sk = _skeptic_fallback(dict(IND, **{"ind:rsi14": 25.0}), good_news, {}, "trading", "short")
    claims = " ".join(o["claim"] for o in sk["objections"])
    assert "oversold" in claims and "positive news" in claims and sk["recommend"] == "defer"
    assert _skeptic_fallback(IND, None, {}, "trading", "short")["recommend"] == "proceed"


# --------------------------------------------------------------------------- end to end (rules mode)
async def _run(cfg, sf, *, shorts: bool, book_cfg=None):
    clock = Clock(time.time())
    await setup_books(sf, [{"book_id": BOOK, "capital": 10_000, "config": book_cfg or trading_cfg([SYM])}])
    last = await seed_pullback(sf, SYM, clock() - 60, down=True)
    await set_crypto(sf, SYM, last, clock())
    lim = _limits(shorts)
    led = ledger(cfg, sf, clock)
    led.limits = lim
    await led.step()
    async with sf() as s:
        await set_state(s, PROVIDER_STATE, {"provider": "rules", "ts": clock()}, "user")
        await s.commit()
    desk = Desk(cfg, sf, ModelCaller(cfg.desk, Budget(cfg.desk, sf), None), clock=clock)
    sched = Scheduler(cfg, sf, desk, order_bounds_dict(lim), load_fee_schedules(ROOT / "config" / "fee_schedules.yaml"),
                      clock=clock)
    res = await sched.scan()
    await sched.work()
    await led.step()
    return res, last


async def test_rules_mode_sells_short_in_a_downtrend_bounce(cfg, sf):
    res, last = await _run(cfg, sf, shorts=True)
    assert res[BOOK]["candidates"] == 1
    async with sf() as s:
        d = (await s.execute(select(Decision).where(Decision.kind == "trade_entry"))).scalars().one()
        o = (await s.execute(select(PaperOrder).where(PaperOrder.decision_id == d.id))).scalars().one()
        fill = (await s.execute(select(PaperFill).where(PaperFill.order_id == o.id))).scalars().one()
        pos = await s.get(BookPosition, (BOOK, SYM))
        prot = {p.kind: p.trigger_price for p in (await s.execute(select(ProtectiveOrder))).scalars()}
    assert d.status == "executed" and d.action == "enter_short", d.final
    assert d.trigger["direction"] == "short"
    assert o.side == "sell" and o.purpose == "entry_short"
    assert o.conditions["min_price"] == pytest.approx(last * 0.995, rel=1e-6) and "max_price" not in o.conditions
    assert o.conditions["target_price"] < last < o.conditions["stop_price"]
    assert fill.effect == "open" and pos is not None and pos.qty < 0
    assert prot["target"] < last < prot["stop"]


async def test_shipped_limits_never_open_a_short(cfg, sf):
    res, _ = await _run(cfg, sf, shorts=False)
    assert res[BOOK]["candidates"] == 0
    async with sf() as s:
        assert list((await s.execute(select(PaperOrder))).scalars()) == []


async def test_book_setting_off_finds_no_short_candidates(cfg, sf):
    res, _ = await _run(cfg, sf, shorts=True, book_cfg=trading_cfg([SYM], short_selling="off"))
    assert res[BOOK]["candidates"] == 0

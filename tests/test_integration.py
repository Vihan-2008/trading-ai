"""End-to-end: candles -> agents -> intent -> risk engine -> paper fill -> ledger; plus lifecycle."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from tests.conftest import synthetic_candles
from trading_ai.agents import ops
from trading_ai.agents.base import AgentContext
from trading_ai.backtest.engine import BacktestParams
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory, upsert
from trading_ai.core.models import (
    Account,
    AgentRun,
    Candle,
    FillRow,
    Incident,
    MarketSnapshot,
    OrderIntent,
    PortfolioSnapshot,
    Position,
    RiskDecisionRow,
)
from trading_ai.core.ops import KILL_SWITCH, TRADING_PAUSED, flag_active, set_state
from trading_ai.core.settings import Settings
from trading_ai.core.timeutil import now_ts
from trading_ai.evaluation import promotion
from trading_ai.llm.grok import GrokClient
from trading_ai.marketdata.kraken import MarketDataError, parse_depth, parse_ohlc, parse_ticker
from trading_ai.orchestrator.service import Orchestrator
from trading_ai.risk.limits import RiskLimits
from trading_ai.risk.service import RiskService
from trading_ai.strategies import registry
from trading_ai.supervisor.service import Supervisor


async def seed_market(sf: SessionFactory, cfg: AppConfig, uptrend: bool = True) -> None:
    interval = cfg.market_data.candle_interval_minutes
    async with sf() as s:
        for i, sym in enumerate(cfg.market_data.symbol_names):
            c = synthetic_candles(
                600,
                seed=10 + i,
                start_price=50_000 / (i * 15 + 1),
                drift=0.0015 if uptrend else -0.0015,
                vol=0.002,
            )
            await upsert(
                s,
                Candle,
                [
                    {
                        "symbol": sym,
                        "interval_min": interval,
                        "ts": float(c.ts[k]),
                        "open": float(c.open[k]),
                        "high": float(c.high[k]),
                        "low": float(c.low[k]),
                        "close": float(c.close[k]),
                        "volume": 10.0,
                    }
                    for k in range(len(c))
                ],
                ["symbol", "interval_min", "ts"],
            )
            px = float(c.close[-1])
            await upsert(
                s,
                MarketSnapshot,
                [
                    {
                        "symbol": sym,
                        "ts": now_ts(),
                        "bid": px * 0.9999,
                        "ask": px * 1.0001,
                        "last": px,
                        "bids": [[px * 0.9999, 50.0], [px * 0.999, 100.0]],
                        "asks": [[px * 1.0001, 50.0], [px * 1.001, 100.0]],
                    }
                ],
                ["symbol"],
                ["ts", "bid", "ask", "last", "bids", "asks"],
            )
        await s.commit()


def make_ctx(cfg: AppConfig, sf: SessionFactory) -> AgentContext:
    return AgentContext(cfg=cfg, sf=sf, llm=GrokClient(None, "https://api.x.ai/v1", "m", cfg.llm))


async def test_full_paper_cycle(cfg: AppConfig, sf: SessionFactory, limits: RiskLimits) -> None:
    await seed_market(sf, cfg)
    risk = RiskService(cfg, sf, limits, "testhash")
    await risk.portfolio_checks(force_snapshot=True)

    orch = Orchestrator(make_ctx(cfg, sf), limits)
    await orch.step()

    async with sf() as s:
        intents = list((await s.execute(select(OrderIntent))).scalars())
    assert intents, "strategy agent should submit intents in a clear uptrend"
    assert all(i.status == "pending" for i in intents)

    # running the step again on the same candle must not duplicate intents (idempotent)
    orch._last_candle.clear()
    await orch.step()
    async with sf() as s:
        assert len(list((await s.execute(select(OrderIntent))).scalars())) == len(intents)

    n = await risk.process_pending()
    assert n == len(intents)
    async with sf() as s:
        decisions = list((await s.execute(select(RiskDecisionRow))).scalars())
        fills = list((await s.execute(select(FillRow))).scalars())
        acct = await s.get(Account, 1)
        positions = list((await s.execute(select(Position))).scalars())
        runs = {r.agent for r in (await s.execute(select(AgentRun))).scalars()}
    assert len(decisions) == len(intents)
    assert all(d.limits_hash == "testhash" for d in decisions)
    assert fills and all(f.notional <= limits.max_order_notional * 1.01 for f in fills)
    assert acct is not None and acct.cash < cfg.portfolio.starting_cash
    # ledger invariant
    basis = sum(p.qty * p.avg_price for p in positions)
    realized = sum(p.realized_pnl for p in positions)
    assert acct.cash + basis == pytest.approx(acct.starting_cash + realized, rel=1e-9)
    assert {"market_analyst", "strategy", "evaluator"} <= runs


async def test_kill_switch_blocks_buys(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    await seed_market(sf, cfg)
    async with sf() as s:
        await set_state(s, KILL_SWITCH, {"active": True, "reason": "test"}, "test")
        await s.commit()
    orch = Orchestrator(make_ctx(cfg, sf), limits)
    await orch.step()
    risk = RiskService(cfg, sf, limits, "h")
    await risk.process_pending()
    async with sf() as s:
        assert not list((await s.execute(select(FillRow))).scalars())
        outcomes = {d.outcome for d in (await s.execute(select(RiskDecisionRow))).scalars()}
    assert outcomes <= {"noop", "rejected"}


async def test_drawdown_trips_kill_switch(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    await seed_market(sf, cfg)
    risk = RiskService(cfg, sf, limits, "h")
    await risk.portfolio_checks()
    async with sf() as s:
        acct = await s.get(Account, 1)
        assert acct is not None
        acct.peak_equity = acct.cash / (1 - limits.max_drawdown_pct - 0.01)
        await s.commit()
    await risk.portfolio_checks()
    async with sf() as s:
        assert await flag_active(s, KILL_SWITCH)


async def test_promotion_requires_approval_and_rollback(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    await seed_market(sf, cfg)
    async with sf() as s:
        champ = await registry.ensure_default_champion(s, "trend_following")
        ch, created = await registry.create_version(
            s,
            "trend_following",
            {"fast_ema": 8, "slow_ema": 30},
            status=registry.CHALLENGER,
            created_by="test",
        )
        assert created
        dup, created2 = await registry.create_version(
            s,
            "trend_following",
            {"fast_ema": 8, "slow_ema": 30},
            status=registry.CHALLENGER,
            created_by="test",
        )
        assert not created2 and dup.id == ch.id
        await s.commit()

        # manual promotion then rollback restores the previous champion
        await registry.promote(s, ch.id, "test", "human")
        await s.commit()
        assert (await registry.get_champion(s)).id == ch.id  # type: ignore[union-attr]
        prev = await registry.rollback(s, "test", "human")
        await s.commit()
        assert prev is not None and prev.id == champ.id
        assert (await s.get(type(ch), ch.id)).status == registry.ROLLED_BACK  # type: ignore[union-attr]


async def test_auto_rollback_on_live_drawdown(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    await seed_market(sf, cfg)
    async with sf() as s:
        champ = await registry.ensure_default_champion(s, "trend_following")
        ch, _ = await registry.create_version(
            s, "mean_reversion", {}, status=registry.CHALLENGER, created_by="t"
        )
        await registry.promote(s, ch.id, "t", "t")
        ch.promoted_at = now_ts() - 3600
        s.add(
            PortfolioSnapshot(
                ts=now_ts() - 1800,
                equity=10_000,
                cash=10_000,
                gross_exposure=0,
                drawdown=0,
                prices={},
            )
        )
        s.add(
            PortfolioSnapshot(
                ts=now_ts() - 60,
                equity=9_000,
                cash=9_000,
                gross_exposure=0,
                drawdown=0.1,
                prices={},
            )
        )
        await s.commit()
        orch = Orchestrator(make_ctx(cfg, sf), limits)
        data = await orch.candles()
        act = await promotion.check_rollback(
            s, data, limits, orch.backtest_params(), cfg.evaluation
        )
        await s.commit()
        assert act.action == "rolled_back" and act.version_id == champ.id
        assert (await registry.get_champion(s)).id == champ.id  # type: ignore[union-attr]


async def test_challenger_needs_shadow_time(
    cfg: AppConfig, sf: SessionFactory, limits: RiskLimits
) -> None:
    await seed_market(sf, cfg)
    async with sf() as s:
        await registry.ensure_default_champion(s, "trend_following")
        await registry.create_version(
            s, "mean_reversion", {}, status=registry.CHALLENGER, created_by="t"
        )
        await s.commit()
        orch = Orchestrator(make_ctx(cfg, sf), limits)
        bp: BacktestParams = orch.backtest_params()
        acts = await promotion.review_challengers(
            s, await orch.candles(), limits, bp, cfg.evaluation
        )
    assert acts == []  # too young: no promotion without shadow evidence


async def test_supervisor_pauses_on_stale_data(cfg: AppConfig, sf: SessionFactory) -> None:
    async with sf() as s:
        await upsert(
            s,
            MarketSnapshot,
            [
                {
                    "symbol": "BTC/USD",
                    "ts": now_ts() - 10_000,
                    "bid": 1,
                    "ask": 1.1,
                    "last": 1,
                    "bids": [],
                    "asks": [],
                }
            ],
            ["symbol"],
        )
        await s.commit()
    sup = Supervisor(Settings(_env_file=None), cfg, sf, services=[])  # type: ignore[call-arg]
    await sup.check_data_and_errors()
    async with sf() as s:
        assert await flag_active(s, TRADING_PAUSED)
        await upsert(
            s,
            MarketSnapshot,
            [
                {
                    "symbol": "BTC/USD",
                    "ts": now_ts(),
                    "bid": 1,
                    "ask": 1.1,
                    "last": 1,
                    "bids": [],
                    "asks": [],
                }
            ],
            ["symbol"],
            ["ts"],
        )
        await s.commit()
    await sup.check_data_and_errors()
    async with sf() as s:
        assert not await flag_active(s, TRADING_PAUSED)


async def test_ops_agent_rule_fallback(cfg: AppConfig, sf: SessionFactory) -> None:
    async with sf() as s:
        s.add(
            Incident(
                ts=now_ts(),
                service="risk",
                severity="critical",
                kind="kill_switch",
                message="test",
                resolved=False,
            )
        )
        await s.commit()
    assert await ops.run(make_ctx(cfg, sf), use_llm=False) == 1
    async with sf() as s:
        inc = (await s.execute(select(Incident))).scalar()
    assert inc is not None and inc.analysis["suggested_action"] == "investigate_manually"


def test_kraken_parsers() -> None:
    ohlc = {
        "error": [],
        "result": {
            "XXBTZUSD": [
                [1700000000, "100", "110", "95", "105", "102", "3.5", 10],
                [1700000300, "105", "106", "104", "105.5", "105", "1.0", 3],
            ],
            "last": 1700000000,
        },
    }
    rows = parse_ohlc(ohlc)
    assert len(rows) == 1 and rows[0].close == 105.0 and rows[0].is_valid()
    t = parse_ticker(
        {
            "error": [],
            "result": {
                "XXBTZUSD": {"a": ["101", "1", "1"], "b": ["100", "1", "1"], "c": ["100.5", "0.1"]}
            },
        }
    )
    assert (t.bid, t.ask, t.last) == (100.0, 101.0, 100.5)
    bids, asks = parse_depth(
        {
            "error": [],
            "result": {
                "X": {
                    "bids": [["99", "1", 0], ["100", "2", 0]],
                    "asks": [["102", "1", 0], ["101", "1", 0]],
                }
            },
        }
    )
    assert bids[0][0] == 100.0 and asks[0][0] == 101.0
    with pytest.raises(MarketDataError):
        parse_ohlc({"error": ["EGeneral:Invalid arguments"], "result": {}})

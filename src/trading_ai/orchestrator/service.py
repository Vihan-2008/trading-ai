"""Orchestrator: schedules the six agents and the strategy lifecycle.

It never executes trades. Its only trading-related output is order *intents*.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from trading_ai.agents import (
    evaluator,
    market_analyst,
    ops,
    portfolio,
    researcher,
    sentiment,
    strategy_agent,
)
from trading_ai.agents.base import AgentContext, record_run
from trading_ai.agents.data import current_weights, load_candles
from trading_ai.agents.schemas import MarketAssessment, SentimentReport
from trading_ai.backtest.engine import BacktestParams
from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.ops import beat, report_incident, set_agent_status
from trading_ai.core.timeutil import now_ts
from trading_ai.evaluation import promotion
from trading_ai.marketdata.discovery import scan as scan_pairs
from trading_ai.marketdata.kraken import KrakenPublicClient
from trading_ai.strategies import registry
from trading_ai.strategies.base import Candles

log = logging.getLogger(__name__)
SERVICE = "orchestrator"
HISTORY_BARS = 5000
# Which bots each scheduled task runs, and what they show while it runs.
TASK_AGENTS: dict[str, tuple[str, ...]] = {
    "strategy": ("market_analyst", "strategy"),
    "rollback": ("strategy",),
    "lifecycle": ("strategy",),
    "sentiment": ("sentiment",),
    "evaluator": ("evaluator",),
    "research": ("researcher",),
    "ops": ("ops",),
    "portfolio": ("portfolio",),
    "market_scan": ("market_scanner",),
}
TASK_STATUS = {
    "strategy": "Analyzing",
    "rollback": "Evaluating",
    "lifecycle": "Evaluating",
    "sentiment": "Analyzing",
    "evaluator": "Evaluating",
    "research": "Evaluating",
    "ops": "Analyzing",
    "portfolio": "Evaluating",
    "market_scan": "Scanning",
}
ALL_AGENTS = (
    "market_analyst",
    "sentiment",
    "strategy",
    "evaluator",
    "researcher",
    "ops",
    "portfolio",
    "market_scanner",
)


class Orchestrator:
    def __init__(self, ctx: AgentContext, sim_limits: Any) -> None:
        self.ctx = ctx
        self.cfg: AppConfig = ctx.cfg
        self.sf: SessionFactory = ctx.sf
        self.limits = sim_limits
        self.assessments: dict[str, MarketAssessment] = {}
        self.sentiments: dict[str, SentimentReport] = {}
        self._last: dict[str, float] = {}
        self._last_candle: dict[str, float] = {}
        self._notes: dict[str, str] = {}  # short result text shown on the bot's dashboard row
        self._seeded = False

    def _due(self, task: str, minutes: float, now: float) -> bool:
        return now - self._last.get(task, 0.0) >= minutes * 60

    async def _guard(self, task: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        bots = TASK_AGENTS.get(task, ())
        for bot in bots:
            await set_agent_status(self.sf, bot, TASK_STATUS[task], task=task)
        try:
            result = await fn()
            self._last[task] = now_ts()
            note = self._notes.pop(task, None)
            for bot in bots:
                await set_agent_status(self.sf, bot, "Idle", task=note, ok=True)
            return result
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("task %s failed", task)
            await report_incident(self.sf, SERVICE, "error", f"task_failed:{task}", str(e)[:2000])
            for bot in bots:
                await set_agent_status(self.sf, bot, "Error", error=str(e))
            self._last[task] = now_ts()  # back off until next interval
            return None

    async def candles(self) -> dict[str, Candles]:
        md = self.cfg.market_data
        async with self.sf() as s:
            return {
                sym: await load_candles(s, sym, md.candle_interval_minutes, HISTORY_BARS)
                for sym in md.symbol_names
            }

    def backtest_params(self) -> BacktestParams:
        return BacktestParams(
            starting_cash=self.cfg.portfolio.starting_cash,
            fee_bps=self.cfg.execution.taker_fee_bps,
            slippage_bps=self.cfg.execution.extra_slippage_bps,
            rebalance_threshold=self.cfg.strategy.rebalance_threshold,
            bars_per_year=self.cfg.market_data.bars_per_year,
        )

    async def portfolio_cycle(self) -> None:
        """Read-only exposure check. Its warnings are shown on the dashboard, not acted on."""
        lim = portfolio.ExposureLimits(
            max_position_pct=self.limits.max_position_pct,
            max_gross_exposure_pct=self.limits.max_gross_exposure_pct,
            max_drawdown_pct=self.limits.max_drawdown_pct,
        )
        report = await portfolio.check(self.sf, lim)
        if report is None:
            self._notes["portfolio"] = "waiting for account"
        else:
            self._notes["portfolio"] = "; ".join(report.warnings) or "exposure within limits"

    async def market_scan_cycle(self) -> None:
        """Read-only pair discovery. Reports eligible pairs; never changes what is traded."""
        client = KrakenPublicClient(timeout=self.cfg.market_data.request_timeout_seconds)
        try:
            reports = await scan_pairs(client, self.cfg.market_data.discovery)
        finally:
            await client.close()
        eligible = [r.pair for r in reports if r.eligible]
        note = f"{len(eligible)} eligible pairs"
        if eligible:
            note += ": " + ", ".join(eligible[:5])
        self._notes["market_scan"] = note

    def _sentiment_mult(self, sym: str, now: float) -> float:
        rep = self.sentiments.get(sym)
        if rep is None or now - rep.ts > self.cfg.llm.sentiment_max_age_minutes * 60:
            return 1.0
        return rep.risk_multiplier

    async def strategy_cycle(self, data: dict[str, Candles], now: float) -> None:
        """On each newly closed candle: analyst -> strategy agent -> order intent."""
        async with self.sf() as s:
            champion = await registry.ensure_default_champion(s, self.cfg.strategy.default_strategy)
            await s.commit()
            _, weights = await current_weights(s)
        llm_due = self._due("analyst_llm", self.cfg.schedule.market_analyst_llm_minutes, now)
        used_llm = False
        for sym, c in data.items():
            if len(c) == 0:
                continue
            last_ts = float(c.ts[-1])
            if self._last_candle.get(sym) == last_ts:
                continue
            use_llm = llm_due and self.ctx.llm.enabled
            label = f"{champion.strategy_name} v{champion.id}"
            await set_agent_status(
                self.sf, "market_analyst", "Analyzing", task="regime check", symbol=sym
            )
            a = await market_analyst.run(self.ctx, sym, c, use_llm=use_llm)
            used_llm = used_llm or use_llm
            self.assessments[sym] = a
            await set_agent_status(
                self.sf, "strategy", "Analyzing", task="build order intent", symbol=sym,
                strategy=label,
            )
            await strategy_agent.run(
                self.ctx,
                champion,
                sym,
                c,
                a.risk_multiplier,
                self._sentiment_mult(sym, now),
                weights.get(sym, 0.0),
            )
            self._last_candle[sym] = last_ts
        if used_llm:
            self._last["analyst_llm"] = now

    async def sentiment_cycle(self, data: dict[str, Candles]) -> None:
        bars_24h = int(24 * 60 / self.cfg.market_data.candle_interval_minutes)
        for sym, c in data.items():
            ret = float(c.close[-1] / c.close[-bars_24h] - 1) if len(c) > bars_24h else None
            self.sentiments[sym] = await sentiment.run(self.ctx, sym, ret)

    async def lifecycle_cycle(self, data: dict[str, Candles]) -> None:
        bp = self.backtest_params()
        async with self.sf() as s:
            actions = await promotion.review_challengers(
                s, data, self.limits, bp, self.cfg.evaluation
            )
            await s.commit()
        for act in actions:
            await record_run(
                self.ctx,
                "lifecycle",
                {"action": act.action, "version_id": act.version_id, "details": act.details},
            )
            if act.action in ("pending_approval", "promoted"):
                await report_incident(
                    self.sf,
                    SERVICE,
                    "info",
                    f"strategy_{act.action}",
                    f"strategy v{act.version_id}: {act.action}",
                )

    async def rollback_check(self, data: dict[str, Candles]) -> None:
        async with self.sf() as s:
            act = await promotion.check_rollback(
                s, data, self.limits, self.backtest_params(), self.cfg.evaluation
            )
            await s.commit()
        if act.action == "rolled_back":
            await record_run(
                self.ctx,
                "lifecycle",
                {"action": "rolled_back", "reinstated": act.version_id, "details": act.details},
            )
            await report_incident(
                self.sf,
                SERVICE,
                "warning",
                "strategy_rolled_back",
                f"champion rolled back; reinstated v{act.version_id}",
                act.details,
            )

    async def research_cycle(self, data: dict[str, Candles]) -> None:
        async with self.sf() as s:
            champion = await registry.ensure_default_champion(s, self.cfg.strategy.default_strategy)
            await s.commit()
        recent = await evaluator.compute_live_metrics(self.ctx, now_ts() - 86400)
        regimes = {
            k: {"regime": v.regime, "vol": v.volatility_ann} for k, v in self.assessments.items()
        }
        await researcher.run(self.ctx, data, self.limits, champion, recent, regimes)

    async def _seed_bots(self) -> None:
        """Every bot gets a dashboard row on the first step, even before its first run."""
        for bot in ALL_AGENTS:
            off = bot == "market_scanner" and not self.cfg.market_data.discovery.enabled
            await set_agent_status(self.sf, bot, "Off" if off else "Starting")
        self._seeded = True

    async def step(self) -> None:
        if not self._seeded:
            await self._seed_bots()
        now = now_ts()
        sch = self.cfg.schedule
        llm_on = self.ctx.llm.enabled
        data = await self.candles()

        await self._guard("strategy", lambda: self.strategy_cycle(data, now))
        if self._due("rollback", 5, now):
            await self._guard("rollback", lambda: self.rollback_check(data))
        if self._due("sentiment", sch.sentiment_minutes, now):
            # runs even without an AI key, so the dashboard shows it as "off" rather than missing
            await self._guard("sentiment", lambda: self.sentiment_cycle(data))
        if self._due("evaluator", sch.evaluator_minutes, now):
            eval_llm = llm_on and self._due("evaluator_llm", sch.evaluator_llm_minutes, now)
            await self._guard("evaluator", lambda: evaluator.run(self.ctx, use_llm=eval_llm))
            if eval_llm:
                self._last["evaluator_llm"] = now
        if self._due("lifecycle", sch.promotion_check_minutes, now):
            await self._guard("lifecycle", lambda: self.lifecycle_cycle(data))
        if self._due("research", sch.researcher_minutes, now):
            await self._guard("research", lambda: self.research_cycle(data))
        if self._due("ops", sch.ops_agent_minutes, now):
            await self._guard("ops", lambda: ops.run(self.ctx, use_llm=llm_on))
        if self._due("portfolio", sch.portfolio_minutes, now):
            await self._guard("portfolio", lambda: self.portfolio_cycle())
        if self.cfg.market_data.discovery.enabled and self._due(
            "market_scan", sch.market_scan_minutes, now
        ):
            await self._guard("market_scan", lambda: self.market_scan_cycle())

    def next_runs(self) -> dict[str, float | None]:
        """Approximate time each agent will next run (epoch seconds), for the dashboard."""
        sch = self.cfg.schedule
        candle_s = self.cfg.market_data.candle_interval_minutes * 60
        # the newest stored candle is the last *closed* one; the next closes one interval later
        candle_next = (
            max(self._last_candle.values()) + 2 * candle_s + 60 if self._last_candle else None
        )

        def nxt(task: str, minutes: float) -> float:
            return self._last.get(task, 0.0) + minutes * 60

        return {
            "market_analyst": candle_next,
            "strategy": candle_next,
            "sentiment": nxt("sentiment", sch.sentiment_minutes),
            "evaluator": nxt("evaluator", sch.evaluator_minutes),
            "researcher": nxt("research", sch.researcher_minutes),
            "ops": nxt("ops", sch.ops_agent_minutes),
        }

    def heartbeat_info(self) -> dict[str, Any]:
        llm = self.ctx.llm
        return {
            "llm_enabled": llm.enabled,
            "llm_circuit_open": llm.circuit_open,
            "llm_provider": llm.provider if llm.enabled else "",
            "llm_label": llm.label if llm.enabled else "",
            "llm_model": llm.model if llm.enabled else "",
            "llm_daily_token_budget": self.cfg.llm.daily_token_budget,
            "next_runs": self.next_runs(),
        }

    async def run_forever(self) -> None:
        log.info(
            "orchestrator started (AI model: %s)",
            f"{self.ctx.llm.label} / {self.ctx.llm.model}"
            if self.ctx.llm.enabled
            else "none, rules-only",
        )
        # Let the first research run wait one interval so data accumulates.
        self._last["research"] = now_ts() - (self.cfg.schedule.researcher_minutes - 30) * 60
        while True:
            try:
                await self.step()
                await beat(self.sf, SERVICE, info=self.heartbeat_info())
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await report_incident(self.sf, SERVICE, "error", "orchestrator_loop_error", str(e))
            await asyncio.sleep(self.cfg.schedule.orchestrator_cycle_seconds)

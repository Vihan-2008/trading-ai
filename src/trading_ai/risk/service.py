"""Risk service process: the ONLY path from an order intent to a (paper) fill.

Loop:
  1. portfolio-level checks (drawdown -> kill switch), daily rollover
  2. for each pending intent: risk check -> simulated fill -> ledger update (one transaction)
  3. periodic portfolio snapshot
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    Account,
    Candle,
    FillRow,
    MarketSnapshot,
    OrderIntent,
    PortfolioSnapshot,
    Position,
    RiskDecisionRow,
    StrategyVersion,
)
from trading_ai.core.ops import (
    KILL_SWITCH,
    TRADING_PAUSED,
    beat,
    flag_active,
    report_incident,
    set_agent_status,
    set_state,
)
from trading_ai.core.timeutil import now_ts, utc_day
from trading_ai.execution.paper import PaperExecutor
from trading_ai.portfolio.ledger import PositionState, apply_fill, scale_buy_to_cash
from trading_ai.risk.engine import (
    Intent,
    MarketView,
    PortfolioView,
    RiskEngine,
    protective_exits,
)
from trading_ai.risk.limits import RiskLimits

log = logging.getLogger(__name__)
SERVICE = "risk"


async def ensure_account(s: AsyncSession, starting_cash: float) -> Account:
    acct = await s.get(Account, 1)
    if acct is None:
        now = now_ts()
        acct = Account(
            id=1,
            cash=starting_cash,
            starting_cash=starting_cash,
            peak_equity=starting_cash,
            day=utc_day(now),
            day_start_equity=starting_cash,
            updated_at=now,
        )
        s.add(acct)
        await s.flush()
    return acct


async def load_marks(
    s: AsyncSession, interval: int
) -> tuple[dict[str, MarketSnapshot], dict[str, float]]:
    snaps = {m.symbol: m for m in (await s.execute(select(MarketSnapshot))).scalars()}
    closes: dict[str, float] = {}
    for sym in snaps:
        c = (
            await s.execute(
                select(Candle.close)
                .where(Candle.symbol == sym, Candle.interval_min == interval)
                .order_by(Candle.ts.desc())
                .limit(1)
            )
        ).scalar()
        if c is not None:
            closes[sym] = float(c)
    return snaps, closes


class RiskService:
    def __init__(self, cfg: AppConfig, sf: SessionFactory, limits: RiskLimits, limits_hash: str):
        self.cfg = cfg
        self.sf = sf
        self.limits = limits
        self.limits_hash = limits_hash
        self.engine = RiskEngine(limits)
        self.executor = PaperExecutor(cfg.execution.taker_fee_bps, cfg.execution.extra_slippage_bps)
        self._last_snapshot = 0.0

    async def _portfolio_view(
        self, s: AsyncSession, acct: Account
    ) -> tuple[PortfolioView, dict[str, MarketSnapshot], dict[str, float]]:
        snaps, closes = await load_marks(s, self.cfg.market_data.candle_interval_minutes)
        open_pos = [p for p in (await s.execute(select(Position))).scalars() if p.qty > 0]
        positions = {p.symbol: p.qty for p in open_pos}
        avg_prices = {p.symbol: p.avg_price for p in open_pos}
        prices: dict[str, float] = {}
        for sym in set(positions) | set(snaps):
            if sym in snaps:
                prices[sym] = (snaps[sym].bid + snaps[sym].ask) / 2
            elif sym in closes:
                prices[sym] = closes[sym]
        hour_ago = now_ts() - 3600
        n_orders = (
            await s.execute(select(func.count(FillRow.id)).where(FillRow.ts >= hour_ago))
        ).scalar() or 0
        pf = PortfolioView(
            cash=acct.cash,
            positions=positions,
            prices=prices,
            peak_equity=acct.peak_equity,
            day_start_equity=acct.day_start_equity,
            orders_last_hour=int(n_orders),
            kill_switch=await flag_active(s, KILL_SWITCH),
            trading_paused=await flag_active(s, TRADING_PAUSED),
            avg_prices=avg_prices,
        )
        return pf, snaps, closes

    async def _update_account_marks(
        self, s: AsyncSession, acct: Account, pf: PortfolioView
    ) -> None:
        now = now_ts()
        eq = pf.equity
        if eq > acct.peak_equity:
            acct.peak_equity = eq
        today = utc_day(now)
        if acct.day != today:
            acct.day = today
            acct.day_start_equity = eq
        acct.updated_at = now

    async def _trigger_kill_switch(self, s: AsyncSession, reason: str) -> None:
        if await flag_active(s, KILL_SWITCH):
            return
        await set_state(s, KILL_SWITCH, {"active": True, "reason": reason, "ts": now_ts()}, SERVICE)
        await s.commit()
        await report_incident(self.sf, SERVICE, "critical", "kill_switch", f"KILL SWITCH: {reason}")

    async def process_intent(self, s: AsyncSession, intent: OrderIntent) -> RiskDecisionRow:
        acct = await ensure_account(s, self.cfg.portfolio.starting_cash)
        pf, snaps, closes = await self._portfolio_view(s, acct)
        snap = snaps.get(intent.symbol)
        market = None
        if snap is not None:
            market = MarketView(
                symbol=intent.symbol,
                bid=snap.bid,
                ask=snap.ask,
                last_close=closes.get(intent.symbol, 0.0),
                age_seconds=now_ts() - snap.ts,
            )
        decision = self.engine.evaluate(Intent(intent.symbol, intent.target_weight), pf, market)
        now = now_ts()
        row = RiskDecisionRow(
            ts=now,
            intent_id=intent.id,
            symbol=intent.symbol,
            outcome=decision.outcome,
            requested_weight=decision.requested_weight,
            approved_weight=decision.approved_weight,
            side=decision.side,
            quantity=decision.quantity,
            notional=decision.notional,
            reasons=decision.reasons,
            limits_hash=self.limits_hash,
        )
        s.add(row)

        if decision.side and decision.quantity > 0 and snap is not None:
            fill = self.executor.simulate_market_order(
                decision.side, decision.quantity, snap.bids, snap.asks
            )
            if fill and fill.side == "buy":
                fill = scale_buy_to_cash(fill, acct.cash)
            if fill:
                pos_row = await s.get(Position, intent.symbol)
                pos = (
                    PositionState(pos_row.qty, pos_row.avg_price, pos_row.realized_pnl)
                    if pos_row
                    else PositionState()
                )
                new_cash, new_pos, realized = apply_fill(acct.cash, pos, fill)
                acct.cash = new_cash
                if pos_row is None:
                    pos_row = Position(symbol=intent.symbol, updated_at=now)
                    s.add(pos_row)
                pos_row.qty, pos_row.avg_price = new_pos.qty, new_pos.avg_price
                pos_row.realized_pnl, pos_row.updated_at = new_pos.realized_pnl, now
                s.add(
                    FillRow(
                        ts=now,
                        intent_id=intent.id,
                        symbol=intent.symbol,
                        side=fill.side,
                        qty=fill.qty,
                        price=fill.avg_price,
                        notional=fill.notional,
                        fee=fill.fee,
                        slippage_bps=fill.slippage_bps,
                        realized_pnl=realized,
                        strategy_version_id=intent.strategy_version_id,
                    )
                )
                log.info(
                    "paper fill %s %s %.8f @ %.2f fee %.2f",
                    fill.side,
                    intent.symbol,
                    fill.qty,
                    fill.avg_price,
                    fill.fee,
                )

        intent.status = "processed"
        intent.processed_at = now
        if decision.halt:
            await set_state(
                s, KILL_SWITCH, {"active": True, "reason": decision.halt, "ts": now}, SERVICE
            )
        return row

    async def enqueue_protective_exits(self) -> int:
        """Turn stop-loss / take-profit triggers into ordinary pending full-exit intents.

        The exit still goes through `process_intent` and the full risk engine, so stale-data,
        spread and price checks apply to it. Only the trigger is new.
        """
        n = 0
        async with self.sf() as s:
            acct = await ensure_account(s, self.cfg.portfolio.starting_cash)
            pf, _, _ = await self._portfolio_view(s, acct)
            for ex in protective_exits(pf, self.limits):
                pos = await s.get(Position, ex.symbol)
                if pos is None:
                    continue
                # Keyed on the position's last update: one trigger per position state, so a
                # pending exit is never duplicated, and a later re-entry gets its own key.
                key = f"protect:{ex.symbol}:{ex.reason}:{pos.updated_at!r}"
                exists = (
                    await s.execute(
                        select(OrderIntent.id).where(OrderIntent.idempotency_key == key)
                    )
                ).first()
                if exists:
                    continue
                s.add(
                    OrderIntent(
                        created_at=now_ts(),
                        symbol=ex.symbol,
                        target_weight=0.0,
                        strategy_version_id=None,
                        idempotency_key=key,
                        reason={
                            "source": "protective_exit",
                            "trigger": ex.reason,
                            "price": ex.price,
                            "avg_price": ex.avg_price,
                        },
                        status="pending",
                    )
                )
                n += 1
                log.warning(
                    "protective exit %s %s price %.2f vs avg %.2f",
                    ex.reason,
                    ex.symbol,
                    ex.price,
                    ex.avg_price,
                )
            await s.commit()
        return n

    async def process_pending(self) -> int:
        n = 0
        async with self.sf() as s:
            ids = list(
                (
                    await s.execute(
                        select(OrderIntent.id)
                        .where(OrderIntent.status == "pending")
                        .order_by(OrderIntent.id)
                        .limit(50)
                    )
                ).scalars()
            )
        for intent_id in ids:
            async with self.sf() as s:
                intent = await s.get(OrderIntent, intent_id)
                if intent is None or intent.status != "pending":
                    continue
                symbol = intent.symbol
                is_exit = bool(intent.reason and intent.reason.get("source") == "protective_exit")
                try:
                    await self.process_intent(s, intent)
                    await s.commit()
                    n += 1
                    await set_agent_status(
                        self.sf,
                        "risk_engine",
                        "Managing Position" if is_exit else "Executing",
                        task="protective exit" if is_exit else "fill order",
                        symbol=symbol,
                        ok=True,
                    )
                except Exception as e:
                    await s.rollback()
                    async with self.sf() as s2:
                        bad = await s2.get(OrderIntent, intent_id)
                        if bad:
                            bad.status = "error"
                            bad.processed_at = now_ts()
                            await s2.commit()
                    await set_agent_status(self.sf, "risk_engine", "Error", error=str(e))
                    await report_incident(
                        self.sf, SERVICE, "error", "intent_failed", f"intent {intent_id}: {e}"
                    )
        if n:
            await set_agent_status(self.sf, "risk_engine", "Idle")
        return n

    async def portfolio_checks(self, force_snapshot: bool = False) -> PortfolioView:
        async with self.sf() as s:
            acct = await ensure_account(s, self.cfg.portfolio.starting_cash)
            pf, _, _ = await self._portfolio_view(s, acct)
            await self._update_account_marks(s, acct, pf)
            halt = self.engine.portfolio_halt_reason(pf)
            now = now_ts()
            if force_snapshot or now - self._last_snapshot >= self.cfg.schedule.snapshot_seconds:
                champ = (
                    await s.execute(
                        select(StrategyVersion.id).where(StrategyVersion.status == "champion")
                    )
                ).scalar()
                eq = pf.equity
                gross = sum(q * pf.prices.get(sym, 0.0) for sym, q in pf.positions.items())
                s.add(
                    PortfolioSnapshot(
                        ts=now,
                        equity=eq,
                        cash=pf.cash,
                        gross_exposure=gross / eq if eq > 0 else 0.0,
                        drawdown=pf.drawdown,
                        prices=pf.prices,
                        strategy_version_id=champ,
                    )
                )
                self._last_snapshot = now
            await s.commit()
            if halt:
                await self._trigger_kill_switch(s, halt)
            return pf

    async def run_forever(self) -> None:
        log.info("risk service started; limits sha256=%s", self.limits_hash)
        async with self.sf() as s:
            await ensure_account(s, self.cfg.portfolio.starting_cash)
            await s.commit()
        await set_agent_status(self.sf, "risk_engine", "Idle")
        errors = 0
        while True:
            try:
                await self.portfolio_checks()
                await self.enqueue_protective_exits()
                n = await self.process_pending()
                errors = 0
                await beat(
                    self.sf, SERVICE, info={"processed": n, "limits_hash": self.limits_hash[:12]}
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                errors += 1
                await report_incident(self.sf, SERVICE, "error", "risk_loop_error", str(e))
                await asyncio.sleep(min(60, 2**errors))
            await asyncio.sleep(self.cfg.schedule.risk_loop_seconds)

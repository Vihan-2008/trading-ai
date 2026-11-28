"""Read-only data access helpers used by agents."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.models import Account, Candle, MarketSnapshot, Position
from trading_ai.strategies.base import Candles


async def load_candles(s: AsyncSession, symbol: str, interval: int, limit: int) -> Candles:
    rows = list(
        (
            await s.execute(
                select(Candle)
                .where(Candle.symbol == symbol, Candle.interval_min == interval)
                .order_by(Candle.ts.desc())
                .limit(limit)
            )
        ).scalars()
    )
    rows.reverse()
    return Candles.from_rows(rows)


async def current_weights(s: AsyncSession) -> tuple[float, dict[str, float]]:
    """(equity, symbol -> weight) as currently marked. Read-only view of the ledger."""
    acct = await s.get(Account, 1)
    if acct is None:
        return 0.0, {}
    snaps = {
        m.symbol: (m.bid + m.ask) / 2 for m in (await s.execute(select(MarketSnapshot))).scalars()
    }
    pos = {p.symbol: p.qty for p in (await s.execute(select(Position))).scalars() if p.qty > 0}
    values = {sym: q * snaps.get(sym, 0.0) for sym, q in pos.items()}
    equity = acct.cash + sum(values.values())
    if equity <= 0:
        return equity, {}
    return equity, {sym: v / equity for sym, v in values.items()}

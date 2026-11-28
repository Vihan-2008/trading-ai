"""`trading-ai service forecast`: Kronos forecasts for the symbols trading books watch.

Off by default (not in supervisor.services). Needs the Kronos environment (torch, vendored code at the
pinned commit, see docs/KRONOS.md); in the main environment the runner reports itself unavailable and the
service only beats "unavailable" - it never writes a fake forecast.

Pinned to the checkpoint that was EVALUATED (docs/KRONOS_EVAL.md), so config/forecast_policy.json, which
is keyed to these revisions, applies. Result of that evaluation: no skill vs last price at any horizon the
app uses, so every forecast is observational (shown on charts, never used to decide).
"""

from __future__ import annotations

from sqlalchemy import select

from trading_ai.core.config import AppConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Book, ModeConfig
from trading_ai.core.settings import Settings
from trading_ai.forecast.kronos_runner import KronosRunner
from trading_ai.forecast.service import ForecastService
from trading_ai.modes.config import TIMEFRAME_MIN, TradingConfig

MODEL = ("NeoQuasar/Kronos-small", "901c26c1332695a2a8f243eb2f37243a37bea320")
TOKENIZER = ("NeoQuasar/Kronos-Tokenizer-base", "0e0117387f39004a9016484a186a908917e22426")
CODE_REVISION = "67b630e67f6a18c9e9be918d9b4337c960db1e9a"
HORIZON = 24  # one 24-step path also yields the 4- and 12-step forecasts (causal prefix)
MAX_CONTEXT = 512


async def forecast_targets(sf: SessionFactory) -> list[tuple[str, int, int, int]]:
    """(symbol, interval, horizon, context) for every symbol of an active crypto trading book."""
    out: set[tuple[str, int, int, int]] = set()
    async with sf() as s:
        for b in (await s.execute(select(Book).where(Book.status == "active", Book.mode == "trading"))).scalars():
            row = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == b.id)
                                   .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
            if row is None:
                continue
            tc = TradingConfig.model_validate(row.config)
            for sym in tc.symbols:
                out.add((sym, TIMEFRAME_MIN[tc.timeframe], HORIZON, MAX_CONTEXT - HORIZON))
    return sorted(out)


async def run_forecast(settings: Settings, cfg: AppConfig, sf: SessionFactory) -> None:
    runner = KronosRunner(MODEL[0], MODEL[1], TOKENIZER[0], TOKENIZER[1], CODE_REVISION,
                          max_context=MAX_CONTEXT, device="cpu")
    targets = await forecast_targets(sf)
    svc = ForecastService(cfg, sf, runner, targets)
    await svc.run_forever(poll_seconds=60)

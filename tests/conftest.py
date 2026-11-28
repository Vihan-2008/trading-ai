from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pytest

from trading_ai.core.config import AppConfig, load_app_config
from trading_ai.core.db import SessionFactory, init_db, make_engine, make_session_factory
from trading_ai.risk.limits import RiskLimits, load_limits
from trading_ai.strategies.base import Candles

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cfg() -> AppConfig:
    return load_app_config(ROOT / "config" / "app.yaml")


@pytest.fixture
def limits() -> RiskLimits:
    return load_limits(ROOT / "config" / "risk_limits.yaml")[0]


@pytest.fixture
async def sf(tmp_path: Path) -> AsyncIterator[SessionFactory]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    await init_db(engine)
    yield make_session_factory(engine)
    await engine.dispose()


def synthetic_candles(
    n: int = 1500,
    seed: int = 7,
    start_price: float = 50_000.0,
    drift: float = 0.0,
    vol: float = 0.004,
    t0: float = 1_700_000_000.0,
    step: float = 300.0,
) -> Candles:
    rng = np.random.default_rng(seed)
    # regime-switching drift so trend strategies have something to do
    drifts = np.repeat(rng.choice([-1.0, 0.0, 1.0], size=n // 100 + 1), 100)[:n] * 0.0008 + drift
    r = rng.normal(drifts, vol)
    close = start_price * np.exp(np.cumsum(r))
    open_ = np.concatenate([[start_price], close[:-1]])
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, vol / 3, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, vol / 3, n)))
    ts = t0 + np.arange(n) * step
    return Candles(ts, open_, high, low, close, np.full(n, 10.0))

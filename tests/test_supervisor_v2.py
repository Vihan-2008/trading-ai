"""Regression: a stale order book for one extra (rotated) symbol must not pause every book."""

from __future__ import annotations

import time

from tests.conftest import ROOT
from tests.test_manual_pause import _settings
from tests.v2_helpers import set_crypto
from trading_ai.core.config import load_app_config
from trading_ai.core.ops import TRADING_PAUSED, get_state


async def test_stale_extra_symbol_does_not_pause_all_trading(sf):
    from trading_ai.supervisor.service import Supervisor

    now = time.time()
    await set_crypto(sf, "BTC/USD", 50_000, now)  # configured core symbols: fresh
    await set_crypto(sf, "ETH/USD", 2_500, now)
    await set_crypto(sf, "DOGE/USD", 0.2, now - 600)  # rotated extra symbol: 10 minutes old
    sup = Supervisor(_settings(), load_app_config(ROOT / "config" / "app.yaml"), sf, services=[])  # type: ignore[arg-type]
    await sup.check_data_and_errors()
    async with sf() as s:
        st = await get_state(s, TRADING_PAUSED)
    assert not (st and st.get("active")), st


async def test_stale_core_symbol_still_pauses(sf):
    from trading_ai.supervisor.service import Supervisor

    now = time.time()
    await set_crypto(sf, "BTC/USD", 50_000, now - 600)
    await set_crypto(sf, "ETH/USD", 2_500, now)
    sup = Supervisor(_settings(), load_app_config(ROOT / "config" / "app.yaml"), sf, services=[])  # type: ignore[arg-type]
    await sup.check_data_and_errors()
    async with sf() as s:
        st = await get_state(s, TRADING_PAUSED)
    assert st and st["active"] and st["kind"] == "stale_market_data"

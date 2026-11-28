"""Rollback past paper short selling: the pre-short image (commit 9f57fc2) needs no shorts open and a limits file
it accepts.

That image only sees positions with qty > 0 and its limits model forbids unknown keys, so it would ignore an open
short and refuse a market_limits.yaml that has a `short:` block. These tests load the OLD commit's own limits code
from Git and prove:
  * deploy/rollback/pre-short-market_limits.yaml is byte-identical to 9f57fc2's market_limits.yaml;
  * the old code accepts it with the current risk_limits.yaml;
  * the old code rejects a market file that switches shorts on (the trap the rollback steps must avoid);
  * trading-book configs the new image stores still load in the old image (the default setting is left out);
  * `trading-ai rollback-check` blocks while a short position, a short entry order, or a stored "off" exists.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

from tests.v2_helpers import Clock, set_crypto, setup_books, trading_cfg
from trading_ai.core.models import BookPosition, PaperOrder
from trading_ai.core.rollback import PRE_SHORT_COMMIT, short_rollback_blockers
from trading_ai.modes.requests import save_config

ROOT = Path(__file__).resolve().parents[1]
PINNED = ROOT / "deploy" / "rollback" / "pre-short-market_limits.yaml"


def _git_show(spec: str) -> bytes:
    done = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True)
    if done.returncode != 0:  # a public copy starts with fresh history: the old commits are not in it
        pytest.skip(f"{spec.split(':')[0]} is not in this clone's history")
    return done.stdout


@pytest.fixture(scope="module")
def old_limits() -> types.ModuleType:
    """risk/limits.py exactly as the pre-short image has it (imports only yaml, pydantic and the stdlib)."""
    source = _git_show(f"{PRE_SHORT_COMMIT}:src/trading_ai/risk/limits.py").decode("utf-8")
    module = types.ModuleType("pre_short_limits")
    sys.modules["pre_short_limits"] = module
    exec(compile(source, "pre_short_limits.py", "exec"), module.__dict__)  # noqa: S102 - trusted repo history
    return module


@pytest.fixture(scope="module")
def old_modes_config() -> types.ModuleType:
    source = _git_show(f"{PRE_SHORT_COMMIT}:src/trading_ai/modes/config.py").decode("utf-8")
    module = types.ModuleType("pre_short_modes_config")
    sys.modules["pre_short_modes_config"] = module
    exec(compile(source, "pre_short_modes_config.py", "exec"), module.__dict__)  # noqa: S102 - trusted repo history
    return module


def test_stored_trading_configs_load_in_the_pre_short_image(old_modes_config: types.ModuleType) -> None:
    from trading_ai.modes.config import TradingConfig

    cfg = trading_cfg(["BTC/USD"])
    stored = cfg.model_dump()
    assert "short_selling" not in stored and cfg.short_selling == "auto"
    old_modes_config.TradingConfig.model_validate(stored)
    assert old_modes_config.TradingConfig.model_validate(stored).model_dump() == stored  # nothing lost
    off = trading_cfg(["BTC/USD"], short_selling="off").model_dump()
    assert off["short_selling"] == "off"  # an explicit choice is kept ...
    with pytest.raises(Exception, match="short_selling"):
        old_modes_config.TradingConfig.model_validate(off)  # ... and is what rollback-check reports
    assert TradingConfig.model_validate(off).short_selling == "off"


def test_pinned_market_limits_match_the_pre_short_commit() -> None:
    assert PINNED.read_bytes() == _git_show(f"{PRE_SHORT_COMMIT}:config/market_limits.yaml")


def test_pre_short_code_accepts_the_pinned_file(old_limits: types.ModuleType) -> None:
    limits, _ = old_limits.load_limits(ROOT / "config" / "risk_limits.yaml", PINNED)
    assert "crypto" in limits.markets


def test_pre_short_code_rejects_a_market_file_with_shorts_on(old_limits: types.ModuleType, tmp_path: Path) -> None:
    data = yaml.safe_load(PINNED.read_text(encoding="utf-8"))
    data["markets"]["crypto"]["short"] = {"enabled": True, "borrow_bps_per_year": 4400}
    bad = tmp_path / "market_limits.yaml"
    bad.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(Exception, match="short"):
        old_limits.load_limits(ROOT / "config" / "risk_limits.yaml", bad)


async def test_rollback_check_blocks_on_open_shorts_and_short_orders(sf) -> None:
    clock = Clock()
    await setup_books(sf, [{"book_id": "trading:crypto", "capital": 10_000, "config": trading_cfg(["BTC/USD"])}])
    await set_crypto(sf, "BTC/USD", 50_000, clock())
    async with sf() as s:
        assert await short_rollback_blockers(s) == []
        s.add(BookPosition(book_id="trading:crypto", symbol="BTC/USD", qty=-0.01, avg_price=50_000.0,
                           updated_at=clock()))
        s.add(PaperOrder(idempotency_key="s1", book_id="trading:crypto", symbol="ETH/USD", side="sell",
                         purpose="entry_short", notional=100.0, status="pending", created_by="test",
                         created_at=clock(), conditions={}))
        s.add(PaperOrder(idempotency_key="b1", book_id="trading:crypto", symbol="ETH/USD", side="buy",
                         purpose="entry", notional=100.0, status="pending", created_by="test",
                         created_at=clock(), conditions={}))
        await s.commit()
        blockers = await short_rollback_blockers(s)
    assert len(blockers) == 2
    assert "holds a short in BTC/USD" in blockers[0] and "sell ETH/USD short" in blockers[1]
    async with sf() as s:
        await save_config(s, "trading:crypto", trading_cfg(["BTC/USD"], short_selling="off"), "test")
        await s.commit()
        blockers = await short_rollback_blockers(s)
    assert len(blockers) == 3 and "Selling short: Off" in blockers[2]

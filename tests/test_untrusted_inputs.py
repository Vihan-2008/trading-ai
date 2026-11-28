"""Untrusted inputs (model output, exchange data, operator typing) cannot change risk decisions
or inject terminal control codes. Each test pins one confirmed issue."""

from __future__ import annotations

import pytest

from tests.conftest import synthetic_candles
from trading_ai.backtest import walkforward
from trading_ai.backtest.engine import BacktestParams
from trading_ai.backtest.walkforward import compare, within
from trading_ai.cli import _show
from trading_ai.llm.grok import extract_json
from trading_ai.risk.limits import RiskLimits
from trading_ai.strategies.base import build_strategy

# --- model output: NaN / Infinity must never be accepted --------------------------------


@pytest.mark.parametrize(
    "text",
    [
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        '{"proposals": [{"params": {"fast_ema": NaN}}]}',
    ],
)
def test_model_output_with_non_finite_numbers_is_rejected(text: str) -> None:
    with pytest.raises(ValueError, match="non-finite"):
        extract_json(text)


def test_ordinary_model_output_still_parses() -> None:
    assert extract_json('{"score": -0.25, "confidence": 0.7}') == {"score": -0.25, "confidence": 0.7}


# --- risk decisions: a NaN metric must fail closed --------------------------------------


def test_within_fails_closed_for_non_finite_values() -> None:
    assert within(0.10, 0.20) is True
    assert within(0.30, 0.20) is False
    assert within(float("nan"), 0.20) is False
    assert within(float("inf"), 0.20) is False
    assert within(0.10, float("nan")) is False


def test_walk_forward_rejects_candidate_whose_drawdown_is_nan(
    monkeypatch: pytest.MonkeyPatch, limits: RiskLimits
) -> None:
    class Result:
        def __init__(self, metrics: dict) -> None:  # type: ignore[type-arg]
            self.metrics = metrics

    def fake_run(strategy, candles, limits, bp, start=0, end=None):  # type: ignore[no-untyped-def]
        if strategy.name == "trend_following" and strategy.params.get("fast_ema") == 12:
            # champion: honest numbers
            return Result({"sharpe": 0.0, "max_drawdown": 0.10, "total_return": 0.0, "n_trades": 20})
        # candidate: better Sharpe everywhere, but a broken (NaN) drawdown
        return Result({"sharpe": 2.0, "max_drawdown": float("nan"), "total_return": 0.5, "n_trades": 20})

    monkeypatch.setattr(walkforward, "run_backtest", fake_run)
    candles = {"BTC/USD": synthetic_candles(n=1500)}
    bp = BacktestParams(10_000.0, 26, 2, 0.02, 105_120.0)
    cand = build_strategy("trend_following", {"fast_ema": 10})
    champ = build_strategy("trend_following", {"fast_ema": 12})
    cmp_ = compare(
        cand,
        champ,
        candles,
        limits,
        bp,
        folds=3,
        min_sharpe_improvement=0.1,
        max_drawdown_tolerance=1.1,
        min_trades=4,
    )
    assert cmp_.accepted is False
    assert any("max drawdown" in r for r in cmp_.reasons)


# --- terminal output: text from outside the process cannot send control codes ---------


def test_terminal_output_is_stripped_of_control_codes() -> None:
    hostile = "BTC/USD\x1b[2J\x1b]0;pwned\x07\r\nnext"
    shown = _show(hostile)
    assert "\x1b" not in shown and "\x07" not in shown and "\r" not in shown and "\n" not in shown
    assert shown.startswith("BTC/USD")


# --- human approval: only versions that passed shadow testing ----------------------------


async def test_cli_approve_refuses_a_challenger_that_never_passed_shadow_testing(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    from trading_ai.cli import _strategy
    from trading_ai.core.db import init_db, make_engine, make_session_factory
    from trading_ai.core.settings import Settings
    from trading_ai.strategies import registry

    url = f"sqlite+aiosqlite:///{tmp_path / 'gate.db'}"
    settings = Settings(_env_file=None, database_url=url)  # type: ignore[call-arg]
    eng = make_engine(url)
    await init_db(eng)
    sf = make_session_factory(eng)
    async with sf() as s:
        v, _ = await registry.create_version(
            s, "trend_following", {"fast_ema": 10}, status=registry.CHALLENGER, created_by="test"
        )
        vid = v.id
        await s.commit()
    await eng.dispose()

    assert await _strategy(settings, "approve", vid) == 2  # refused: not shadow-tested
    async with sf() as s:
        assert (await s.get(type(v), vid)).status == registry.CHALLENGER
    await make_engine(url).dispose()

"""Forecast package tests. No torch, no network: the Kronos runner is replaced by a fake."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Candle, Forecast, Heartbeat
from trading_ai.forecast.candles import Validated, validate_closed
from trading_ai.forecast.kronos_runner import KronosRunner
from trading_ai.forecast.policy import forecast_allowed, load_policy
from trading_ai.forecast.service import ForecastService

H = 3600.0
T0 = 1_700_000_000.0 - (1_700_000_000.0 % H)
SHA = "a" * 40


def bars(n: int, t0: float = T0, step: float = H, px: float = 100.0) -> dict[str, np.ndarray]:
    ts = t0 + np.arange(n) * step
    close = px + np.arange(n, dtype=float)
    open_ = close - 0.5
    return {
        "ts": ts, "open": open_, "high": close + 1.0, "low": open_ - 1.0, "close": close,
        "volume": np.full(n, 2.0),
    }


def run_validate(b: dict[str, np.ndarray], now: float, min_bars: int = 3) -> Validated | str:
    return validate_closed(
        b["ts"], b["open"], b["high"], b["low"], b["close"], b["volume"],
        interval_min=60, now=now, min_bars=min_bars,
    )


# ------------------------------------------------------------------ candle validation
def test_valid_series_cutoff_and_amount() -> None:
    b = bars(5)
    v = run_validate(b, now=T0 + 5 * H)
    assert isinstance(v, Validated)
    assert len(v) == 5 and v.gaps_dropped == 0
    assert v.cutoff_ts == T0 + 5 * H
    assert np.allclose(v.amount, b["close"] * b["volume"])


def test_unclosed_last_candle_dropped() -> None:
    b = bars(5)
    v = run_validate(b, now=T0 + 4 * H + 10)  # last bar opened at T0+4H, closes at T0+5H
    assert isinstance(v, Validated)
    assert len(v) == 4
    assert v.cutoff_ts == T0 + 4 * H


def test_gap_keeps_last_contiguous_segment() -> None:
    b = bars(10)
    b["ts"] = b["ts"].copy()
    b["ts"][6:] += H  # one missing hour between bar 5 and bar 6
    v = run_validate(b, now=1e12)
    assert isinstance(v, Validated)
    assert len(v) == 4 and v.gaps_dropped == 6
    assert v.ts[0] == b["ts"][6]
    short = run_validate(b, now=1e12, min_bars=5)
    assert isinstance(short, str) and "contiguous" in short


def test_bad_ohlc_rejected() -> None:
    cases: list[tuple[str, Any, str]] = [
        ("high", lambda a: a.__setitem__(2, a[2] - 5), "high below"),
        ("low", lambda a: a.__setitem__(2, a[2] + 5), "low above"),
        ("close", lambda a: a.__setitem__(1, np.nan), "non-finite"),
        ("open", lambda a: a.__setitem__(1, -1.0), "non-positive"),
        ("volume", lambda a: a.__setitem__(1, -1.0), "negative volume"),
    ]
    for col, mutate, msg in cases:
        b = bars(5)
        b[col] = b[col].copy()
        mutate(b[col])
        res = run_validate(b, now=1e12)
        assert isinstance(res, str) and msg in res, (col, res)


def test_duplicates_and_unsorted() -> None:
    b = bars(5)
    dup = {k: np.insert(v, 3, v[2]) for k, v in b.items()}  # exact duplicate of bar 2
    v = run_validate(dup, now=1e12)
    assert isinstance(v, Validated) and len(v) == 5
    conflict = {k: val.copy() for k, val in dup.items()}
    conflict["close"][3] += 0.25
    res = run_validate(conflict, now=1e12)
    assert isinstance(res, str) and "conflicting duplicate" in res
    unsorted = {k: v[::-1].copy() for k, v in b.items()}
    res = run_validate(unsorted, now=1e12)
    assert isinstance(res, str) and "sorted" in res


# ------------------------------------------------------------------ service
class FakeRunner:
    model_id = "NeoQuasar/Kronos-test"
    model_revision = SHA
    tokenizer_id = "NeoQuasar/Kronos-Tokenizer-test"
    tokenizer_revision = "b" * 40
    code_revision = "c" * 40
    max_context = 512

    def __init__(self, ok: bool = True, fail: bool = False) -> None:
        self.ok = ok
        self.fail = fail
        self.calls: list[tuple[float, int]] = []

    def available(self) -> tuple[bool, str]:
        return (True, "ok") if self.ok else (False, "torch not installed")

    def predict(self, v: Validated, horizon_steps: int, samples: int = 8, T: float = 1.0,
                top_p: float = 0.9, seed: int = 0) -> dict[str, Any]:
        self.calls.append((v.cutoff_ts, horizon_steps))
        if self.fail:
            raise RuntimeError("CUDA out of memory token=hf_abcdefghijklmnop")
        last = float(v.close[-1])
        step = v.interval_min * 60.0
        return {
            "path": [[v.cutoff_ts + (k + 1) * step, last + k, last + k - 1, last + k + 1]
                     for k in range(horizon_steps)],
            "last_close": last,
            "range_method": "10th-90th percentile of 8 fake paths; not a confidence interval",
            "context_len": len(v),
            "sample_count": samples,
            "params": {"T": T, "top_p": top_p, "seed": seed},
        }


async def add_candles(sf: SessionFactory, b: dict[str, np.ndarray], symbol: str = "BTC/USD") -> None:
    async with sf() as s:
        for i in range(len(b["ts"])):
            s.add(Candle(symbol=symbol, interval_min=60, ts=float(b["ts"][i]),
                         open=float(b["open"][i]), high=float(b["high"][i]),
                         low=float(b["low"][i]), close=float(b["close"][i]),
                         volume=float(b["volume"][i])))
        await s.commit()


async def forecasts(sf: SessionFactory) -> list[Forecast]:
    async with sf() as s:
        return list((await s.execute(select(Forecast).order_by(Forecast.id))).scalars().all())


async def heartbeat(sf: SessionFactory) -> Heartbeat | None:
    async with sf() as s:
        return await s.get(Heartbeat, "forecast")


async def test_service_persists_and_dedupes(sf: SessionFactory) -> None:
    b = bars(30)
    await add_candles(sf, b)
    now = [T0 + 30 * H + 5]
    runner = FakeRunner()
    svc = ForecastService(None, sf, runner, [("BTC/USD", 60, 4, 20)], clock=lambda: now[0])
    await svc.step()
    rows = await forecasts(sf)
    assert len(rows) == 1
    f = rows[0]
    assert f.status == "ok" and f.error is None
    assert (f.symbol, f.interval_min, f.horizon_steps) == ("BTC/USD", 60, 4)
    assert f.cutoff_ts == T0 + 30 * H
    assert f.model_id == runner.model_id and f.model_revision == SHA
    assert f.tokenizer_id == runner.tokenizer_id and f.tokenizer_revision == "b" * 40
    assert f.code_revision == "c" * 40
    assert f.context_len == 20 and f.sample_count == 8
    assert f.last_close == float(b["close"][-1])
    assert f.path is not None and len(f.path) == 4 and f.path[0][0] == f.cutoff_ts + H
    assert f.range_method and "not a confidence interval" in f.range_method
    assert f.params is not None and f.generated_at == now[0]
    hb = await heartbeat(sf)
    assert hb is not None and hb.status == "ok" and hb.info and hb.info["computed"] == 1

    # same cutoff -> no recompute
    await svc.step()
    assert len(runner.calls) == 1 and len(await forecasts(sf)) == 1

    # new closed candle -> new forecast
    nb = bars(1, t0=T0 + 30 * H, px=float(b["close"][-1]) + 1)
    await add_candles(sf, nb)
    now[0] = T0 + 31 * H + 5
    await svc.step()
    rows = await forecasts(sf)
    assert len(rows) == 2 and rows[1].cutoff_ts == T0 + 31 * H
    assert len(runner.calls) == 2


async def test_service_unclosed_candle_not_used(sf: SessionFactory) -> None:
    await add_candles(sf, bars(30))
    runner = FakeRunner()
    svc = ForecastService(None, sf, runner, [("BTC/USD", 60, 4, 20)],
                          clock=lambda: T0 + 29 * H + 60)  # last bar still open
    await svc.step()
    rows = await forecasts(sf)
    assert len(rows) == 1 and rows[0].cutoff_ts == T0 + 29 * H


async def test_service_failure_writes_failed_row(sf: SessionFactory) -> None:
    await add_candles(sf, bars(30))
    runner = FakeRunner(fail=True)
    svc = ForecastService(None, sf, runner, [("BTC/USD", 60, 4, 20)], clock=lambda: 1e12)
    await svc.step()
    rows = await forecasts(sf)
    assert len(rows) == 1
    f = rows[0]
    assert f.status == "failed" and f.path is None and f.range_method is None
    assert f.error and "RuntimeError" in f.error
    assert "hf_abcdefghijklmnop" not in f.error  # secret-looking text redacted
    assert len(f.error) <= 500


async def test_service_insufficient_data_writes_nothing(sf: SessionFactory) -> None:
    await add_candles(sf, bars(10))
    svc = ForecastService(None, sf, FakeRunner(), [("BTC/USD", 60, 4, 20)], clock=lambda: 1e12)
    out = await svc.step()
    assert await forecasts(sf) == []
    assert "BTC/USD/60m" in out["invalid"]


async def test_service_unavailable_runner(sf: SessionFactory) -> None:
    await add_candles(sf, bars(30))
    runner = FakeRunner(ok=False)
    svc = ForecastService(None, sf, runner, [("BTC/USD", 60, 4, 20)], clock=lambda: 1e12)
    await svc.step()
    assert await forecasts(sf) == []
    assert runner.calls == []
    hb = await heartbeat(sf)
    assert hb is not None and hb.status == "unavailable"
    assert hb.info == {"reason": "torch not installed"}


def test_real_runner_unavailable_without_pins() -> None:
    r = KronosRunner("NeoQuasar/Kronos-small", "main", "NeoQuasar/Kronos-Tokenizer-base", SHA,
                     SHA, 512)
    ok, why = r.available()
    assert not ok and "model_revision" in why


# ------------------------------------------------------------------ policy
def test_policy(tmp_path: Path) -> None:
    missing = load_policy(tmp_path / "nope.json")
    ok, why = forecast_allowed(missing, 60, 12, "trading")
    assert not ok and "not found" in why
    assert forecast_allowed(None, 60, 12, "trading")[0] is False

    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"generated_at": 0, "model": {}, "entries": [
        {"interval_min": 60, "horizon_steps": 12, "use_in_decisions": True, "reason": "passed"},
        {"interval_min": 60, "horizon_steps": 4, "use_in_decisions": False, "reason": "no skill"},
        {"interval_min": 1440, "horizon_steps": 5, "use_in_decisions": True, "reason": "x"},
    ]}), encoding="utf-8")
    pol = load_policy(p)
    assert forecast_allowed(pol, 60, 12, "trading") == (True, "passed")
    assert forecast_allowed(pol, 60, 4, "trading")[0] is False
    assert forecast_allowed(pol, 240, 6, "trading")[0] is False
    # investing never uses forecasts, even when an entry says true
    assert forecast_allowed(pol, 60, 12, "investing")[0] is False
    assert forecast_allowed(pol, 1440, 5, "investing")[0] is False

    # a policy evaluated for one checkpoint does not license another
    pol["model"] = {"model_id": "NeoQuasar/Kronos-small", "model_revision": SHA}
    assert forecast_allowed(pol, 60, 12, "trading", "NeoQuasar/Kronos-small", SHA)[0] is True
    assert forecast_allowed(pol, 60, 12, "trading", "NeoQuasar/Kronos-mini", SHA)[0] is False
    assert forecast_allowed(pol, 60, 12, "trading", "NeoQuasar/Kronos-small", "b" * 40)[0] is False

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert forecast_allowed(load_policy(bad), 60, 12, "trading")[0] is False

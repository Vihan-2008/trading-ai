"""Strategy Lab: the overfitting / underfitting checks are calibrated (noise never passes, a planted edge does),
results serialise, nothing looks ahead, the lab only reads, and the API runs one job at a time."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import numpy as np
import pytest

from trading_ai.api.app import create_app
from trading_ai.api.v2 import V2Context
from trading_ai.core.models import Book, BookPosition, Candle
from trading_ai.desk.budget import Budget
from trading_ai.lab import montecarlo, overfit, tuning
from trading_ai.lab.data import LabError, align_days, canonical
from trading_ai.lab.service import _state
from trading_ai.lab.sim import Setup, lab_limits, run
from trading_ai.lab.strategies import (
    LAB_STRATEGIES,
    Hold,
    MACrossover,
    TrendFollowing,
    build,
    grid_settings,
)
from trading_ai.risk.limits import load_limits
from trading_ai.strategies.base import Candles

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "trading_ai"
H = {"X-Trading-AI": "1"}
DAY = 86400.0


def walk(n: int, seed: int, regime: int = 0, drift: float = 0.004, vol: float = 0.012, t0: float = 1.6e9) -> Candles:
    """Daily candles: a pure random walk (regime=0), or alternating up and down trends of `regime` days."""
    rng = np.random.default_rng(seed)
    d = np.zeros(n) if regime == 0 else np.repeat(np.where(np.arange(n // regime + 1) % 2 == 0, 1.0, -1.0),
                                                   regime)[:n] * drift
    close = 100.0 * np.exp(np.cumsum(d + rng.normal(0, vol, n)))
    open_ = np.concatenate([[100.0], close[:-1]])
    ts = t0 + np.arange(n) * DAY
    return Candles(ts, open_, np.maximum(open_, close) * 1.002, np.minimum(open_, close) * 0.998, close, np.ones(n))


def setup_for(candles: dict[str, Candles], limits, cost: float = 10.0) -> Setup:
    return Setup("us", tuple(sorted(candles)), 252.0, cost, lab_limits(limits, len(candles)))


def dumps(x: object) -> str:
    return json.dumps(x, allow_nan=False)


# ------------------------------------------------------------------ calibration
def test_noise_is_never_called_robust(limits):
    picks = []
    for seed in range(5):
        c = {"A": walk(500, seed), "B": walk(500, 100 + seed)}
        s = setup_for(c, limits)
        assert tuning.walk_forward(MACrossover, c, s, folds=3)["verdict"]["label"] != overfit.ROBUST
        picks.append(tuning.learn(c, s, list(LAB_STRATEGIES.values()))["pick"])
    assert picks == [None] * 5


@pytest.mark.parametrize("cls,seed", [(MACrossover, 31), (MACrossover, 108)]
                         + [(TrendFollowing, s) for s in (31, 73, 98, 124, 186)])
def test_noise_seeds_once_passed_by_the_equal_settings_excuse_stay_not_robust(limits, cls, seed):
    """Pinned from a 200-seed noise sweep: these passed only because PBO was excused when the pick rarely lost.
    Long-biased tools no longer get that excuse (drift makes every setting look fine)."""
    c = {"A": walk(700, seed), "B": walk(700, 1000 + seed)}
    v = tuning.walk_forward(cls, c, setup_for(c, limits), folds=4)["verdict"]
    assert v["label"] != overfit.ROBUST


def test_a_planted_trend_edge_is_found(limits):
    found = 0
    for seed in range(3):
        c = {"A": walk(700, seed, regime=90), "B": walk(700, 50 + seed, regime=110, drift=0.0035)}
        s = setup_for(c, limits)
        wf = tuning.walk_forward(MACrossover, c, s)
        assert wf["verdict"]["label"] not in (overfit.OVERFIT, overfit.UNDERFIT)
        assert wf["out_of_sample"]["sharpe"] > wf["hold_out_of_sample"]["sharpe"]
        found += tuning.learn(c, s, list(LAB_STRATEGIES.values()))["pick"] is not None
    assert found >= 2


def test_verdict_labels():
    common = {"oos_trades": 20, "min_trades": 4, "oos_bars": 200}
    assert overfit.verdict(is_sharpe=2.0, oos_sharpe=-0.5, hold_is_sharpe=0.5, hold_oos_sharpe=0.3, **common)["label"] == overfit.OVERFIT
    assert overfit.verdict(is_sharpe=0.2, oos_sharpe=0.1, hold_is_sharpe=0.8, hold_oos_sharpe=0.6, **common)["label"] == overfit.UNDERFIT
    assert overfit.verdict(is_sharpe=1.2, oos_sharpe=1.0, hold_is_sharpe=0.3, hold_oos_sharpe=0.2, pbo=0.1, dsr=0.97,
                           **common)["label"] == overfit.ROBUST
    # good on later data but worse than holding is not robust
    assert overfit.verdict(is_sharpe=1.2, oos_sharpe=0.5, hold_is_sharpe=0.3, hold_oos_sharpe=0.9, pbo=0.1, dsr=0.97,
                           **common)["label"] == overfit.MIXED
    thin = overfit.verdict(is_sharpe=2, oos_sharpe=2, hold_is_sharpe=0, hold_oos_sharpe=0, oos_trades=1, min_trades=4,
                           oos_bars=200)
    assert thin["label"] == overfit.THIN


def test_luck_bar_rises_with_independent_tries_not_with_copies():
    rng = np.random.default_rng(1)
    base = rng.normal(0, 0.01, 500)
    copies = np.column_stack([base + rng.normal(0, 1e-5, 500) for _ in range(40)])
    independent = rng.normal(0, 0.01, (500, 40))
    assert overfit.effective_trials(copies) < 2
    assert overfit.effective_trials(independent) > 35
    one = overfit.deflated_sharpe(base, None, 252)
    many = overfit.deflated_sharpe(base, independent, 252)
    assert one["luck_threshold_sharpe"] == 0 and many["luck_threshold_sharpe"] > 1.0
    assert many["dsr"] < one["psr"]


def test_pbo_on_noise_and_on_a_real_winner():
    rng = np.random.default_rng(3)
    noise = rng.normal(0, 0.01, (800, 20))
    p = overfit.pbo_cscv(noise)
    assert p is not None and 0.2 < p["pbo"] < 0.8
    edge = noise.copy()
    edge[:, 0] += 0.004  # one setting is genuinely better everywhere
    p2 = overfit.pbo_cscv(edge)
    assert p2 is not None and p2["pbo"] < 0.1
    assert overfit.pbo_cscv(noise[:30]) is None


def test_minimum_track_record():
    assert overfit.min_track_record(0.0, 0, 3, 0, 0.9) is None
    short = overfit.min_track_record(0.2, 0, 3, 0, 0.9)
    long_ = overfit.min_track_record(0.05, 0, 3, 0, 0.9)
    assert short is not None and long_ is not None and long_ > short


# ------------------------------------------------------------------ simulation
def test_no_look_ahead(limits):
    c = {"A": walk(400, 4, regime=60), "B": walk(400, 5)}
    s = setup_for(c, limits)
    strat = build("ma_crossover", {"fast": 5, "slow": 30})
    full = run(strat, c, s, 30)
    k = 250
    cut = {sym: Candles(x.ts[:k], x.open[:k], x.high[:k], x.low[:k], x.close[:k], x.volume[:k]) for sym, x in c.items()}
    part = run(strat, cut, s, 30)
    assert np.allclose(full.equity[: len(part.equity)], part.equity)


def test_sizing_is_pinned_to_the_full_slot():
    mr = build("mean_reversion")
    assert mr.params["weight"] == 1.0
    with pytest.raises(LabError):
        grid_settings(LAB_STRATEGIES["mean_reversion"], {"weight": [0.2, 0.5]})


def test_every_tool_result_is_strict_json(limits):
    c = {"A": walk(420, 8), "B": walk(420, 9, regime=70)}
    s = setup_for(c, limits)
    dumps(tuning.backtest(build("ma_crossover", {"fast": 10, "slow": 40}), c, s))
    dumps(tuning.walk_forward(MACrossover, c, s, folds=3))
    dumps(tuning.sensitivity(MACrossover, {"fast": 10, "slow": 40}, c, s, pair=("fast", "slow")))
    dumps(tuning.learn(c, s, list(LAB_STRATEGIES.values())))
    # flat prices: nothing ever trades, every return is zero
    flat = Candles(c["A"].ts, np.full(420, 50.0), np.full(420, 50.0), np.full(420, 50.0), np.full(420, 50.0), np.ones(420))
    f = {"A": flat}
    fs = setup_for(f, limits)
    dumps(tuning.backtest(build("ma_crossover", {"fast": 10, "slow": 40}), f, fs))
    dumps(tuning.walk_forward(MACrossover, f, fs, folds=3))
    dumps(tuning.sensitivity(MACrossover, None, f, fs))
    dumps(tuning.learn(f, fs, list(LAB_STRATEGIES.values())))
    dumps(montecarlo.simulate({"A": flat.close, "B": c["B"].close}, flat.ts, {"A": 0.5, "B": 0.5}, paths=500))


def test_short_history_is_refused_with_a_reason(limits):
    c = {"A": walk(90, 1)}
    s = setup_for(c, limits)
    with pytest.raises(LabError, match="warm-up"):
        tuning.walk_forward(MACrossover, c, s)
    with pytest.raises(LabError):
        tuning.backtest(build("ma_crossover", {"fast": 20, "slow": 80}), c, s)


def test_walk_forward_drops_settings_that_need_too_much_history(limits):
    c = {"A": walk(280, 2, regime=60)}
    r = tuning.walk_forward(MACrossover, c, setup_for(c, limits), folds=3)
    assert r["settings_dropped"] > 0 and r["warmup"] <= 280
    assert r["out_of_sample"]["trades"] == sum(f["test"]["trades"] for f in r["folds"])


def test_hold_baseline_holds():
    c = walk(50, 1)
    assert Hold().target_weights(c, 252).min() == 1.0


# ------------------------------------------------------------------ Monte Carlo
def test_monte_carlo_matches_a_known_distribution():
    rng = np.random.default_rng(11)
    r = rng.normal(0.0, 0.01, 3000)
    close = 100 * np.cumprod(1 + np.concatenate([[0.0], r]))
    ts = np.arange(len(close)) * DAY
    out = montecarlo.simulate({"X": close}, ts, {"X": 1.0}, horizon=1, paths=20000, mean_block=1.0)
    assert out["var95"] == pytest.approx(0.01645, rel=0.12)
    assert 0.45 < out["prob_loss"] < 0.55
    assert out["model_check"]["reading"].startswith("consistent")
    half = montecarlo.simulate({"X": close}, ts, {"X": 0.5}, horizon=1, paths=20000, mean_block=1.0)
    assert half["var95"] == pytest.approx(out["var95"] / 2, rel=0.12)


def test_monte_carlo_refuses_bad_portfolios():
    close = np.linspace(100, 120, 200)
    ts = np.arange(200) * DAY
    with pytest.raises(LabError):
        montecarlo.simulate({"X": close}, ts, {"X": 1.2})
    with pytest.raises(LabError):
        montecarlo.simulate({"X": close}, ts, {"X": 0.0})
    with pytest.raises(LabError):
        montecarlo.simulate({"X": close[:30]}, ts[:30], {"X": 1.0})


def test_block_bootstrap_indices_stay_in_range():
    idx = montecarlo.block_indices(np.random.default_rng(0), 50, 200, 30, 5.0)
    assert idx.shape == (200, 30) and idx.min() >= 0 and idx.max() < 50
    runs = np.mean(np.diff(idx, axis=1) == 1)
    assert 0.7 < runs < 0.9  # about 1 - 1/5 of steps continue a block


def test_kupiec():
    assert montecarlo.kupiec(50, 1000, 0.05) == pytest.approx(1.0)
    assert montecarlo.kupiec(120, 1000, 0.05) < 0.001


# ------------------------------------------------------------------ data helpers
def test_symbol_spellings():
    assert canonical("US-SPY") == "US:SPY"
    assert canonical("spy", "us") == "US:SPY"
    assert canonical("BTC-USD") == "BTC/USD"
    assert canonical("ETH", "crypto") == "ETH/USD"
    assert canonical("NSE_TCS") == "NSE:TCS"
    with pytest.raises(LabError):
        canonical("SPY")
    with pytest.raises(LabError):
        canonical("<script>")


def test_align_days_matches_stock_and_crypto_stamps():
    stock = walk(10, 1, t0=1.7e9 - (1.7e9 % DAY) + 14.5 * 3600)  # session-open stamps
    coin = walk(12, 2, t0=1.7e9 - (1.7e9 % DAY))  # midnight stamps
    ts, out = align_days({"S": stock, "C": coin})
    assert len(ts) == 10 and len(out["S"]) == len(out["C"]) == 10


# ------------------------------------------------------------------ boundaries
def test_lab_only_reads_and_stays_out_of_the_trading_path():
    for f in (SRC / "lab").rglob("*.py"):
        src = f.read_text(encoding="utf-8")
        for pat in (r"\bs\.(add|add_all|delete|merge)\(", r"\.commit\(", r"\.flush\(", r"(?<!np\.)\binsert\(", r"\bupdate\(\s*[A-Z]"):
            assert not re.search(pat, src), f"{f.name} writes to the database ({pat})"
        assert not re.search(r"from trading_ai\.(agents|llm|orchestrator|desk|execution|portfolio)\b", src), f.name
    for pkg in ("agents", "llm", "orchestrator", "desk", "risk", "modes", "execution", "portfolio"):
        for f in (SRC / pkg).rglob("*.py"):
            assert "trading_ai.lab" not in f.read_text(encoding="utf-8"), f"{pkg}/{f.name} imports the lab"


# ------------------------------------------------------------------ API
async def _seed(sf, symbols: dict[str, Candles]) -> None:
    async with sf() as s:
        for sym, c in symbols.items():
            for i in range(len(c)):
                s.add(Candle(symbol=sym, interval_min=1440, ts=float(c.ts[i]), open=float(c.open[i]),
                             high=float(c.high[i]), low=float(c.low[i]), close=float(c.close[i]), volume=1.0))
        await s.commit()


def _app(cfg, sf):
    lim, digest = load_limits(ROOT / "config" / "risk_limits.yaml")
    return create_app(sf, v2=V2Context(cfg=cfg, limits=lim, limits_hash=digest,
                                       budget_summary=Budget(cfg.desk, sf).summary))


async def _wait(c: httpx.AsyncClient) -> dict:
    for _ in range(600):
        job = (await c.get("/api/v2/lab/job")).json()["job"]
        if job and job["status"] != "running":
            return job
        await asyncio.sleep(0.05)
    raise AssertionError("lab job did not finish")


async def test_api_runs_one_job_at_a_time(cfg, sf):
    await _seed(sf, {"BTC/USD": walk(400, 1, regime=80), "ETH/USD": walk(400, 2)})
    app = _app(cfg, sf)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        opts = (await c.get("/api/v2/lab/options")).json()
        assert [x[0] for x in opts["symbols"]["crypto"]] == ["BTC/USD", "ETH/USD"]
        assert (await c.post("/api/v2/lab/run", json={"tool": "learn", "market": "crypto"})).status_code == 403
        r = await c.post("/api/v2/lab/run", json={"tool": "learn", "market": "crypto"}, headers=H)
        assert r.status_code == 200 and r.json()["status"] == "running"
        busy = await c.post("/api/v2/lab/run", json={"tool": "backtest", "market": "crypto"}, headers=H)
        assert busy.status_code == 409
        job = await _wait(c)
        assert job["status"] == "done", job["error"]
        assert job["result"]["tool"] == "learn" and job["result"]["symbols"] == ["BTC/USD", "ETH/USD"]
        dumps(job["result"])

        bad = await c.post("/api/v2/lab/run", json={"tool": "backtest", "strategy": "nope"}, headers=H)
        assert bad.status_code == 422
        missing = await c.post("/api/v2/lab/run", json={"tool": "backtest", "symbols": ["SOL-USD"]}, headers=H)
        assert missing.status_code == 422 and "SOL/USD" in missing.json()["detail"]
        extra = await c.post("/api/v2/lab/run", json={"tool": "backtest", "symbols": ["BTC/USD"], "x": 1}, headers=H)
        assert extra.status_code == 422
        assert not _state.busy


async def test_api_monte_carlo_on_a_book(cfg, sf):
    await _seed(sf, {"BTC/USD": walk(300, 3), "ETH/USD": walk(300, 4)})
    async with sf() as s:
        s.add(Book(id="trading:crypto", mode="trading", market="crypto", currency="USD", cash=4000.0,
                   created_at=0.0, updated_at=0.0))
        s.add(BookPosition(book_id="trading:crypto", symbol="BTC/USD", qty=30.0, avg_price=100.0, updated_at=0.0))
        await s.commit()
    app = _app(cfg, sf)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        r = await c.post("/api/v2/lab/run", json={"tool": "montecarlo", "book": "trading:crypto", "paths": 1000}, headers=H)
        assert r.status_code == 200, r.text
        job = await _wait(c)
        res = job["result"]
        assert job["status"] == "done" and res["tool"] == "montecarlo"
        assert [x["symbol"] for x in res["holdings"]] == ["BTC/USD"]
        assert 0 < res["invested"] < 1 and res["cash"] == pytest.approx(1 - res["invested"], abs=1e-3)
        empty = await c.post("/api/v2/lab/run", json={"tool": "montecarlo", "book": "investing:us"}, headers=H)
        assert empty.status_code == 422


# ------------------------------------------------------------------ long-short: pairs and statistical arbitrage
def _ls_setup(n: int):
    from trading_ai.lab import longshort

    return longshort.setup_for("us", tuple("ABCDEF"[:n]), 252.0, 3.0)


def test_pairs_finds_a_planted_spread_and_not_noise():
    from trading_ai.lab import longshort

    rng = np.random.default_rng(1)
    T = 900
    ts = np.arange(T) * 86400.0
    b = np.cumsum(rng.normal(0, 0.02, T))
    s = np.zeros(T)
    for t in range(1, T):
        s[t] = 0.85 * s[t - 1] + rng.normal(0, 0.02)
    noise = [np.cumsum(rng.normal(0, 0.02, T)) for _ in range(4)]
    px = np.exp(np.column_stack([0.1 + b + s, b, *noise])) * 100
    r = longshort.walk_forward("pairs", px, ts, _ls_setup(6))
    assert r["verdict"]["label"] == "robust" and r["verdict"]["robust_via"] in ("strict", "equal_settings")
    assert r["final_pairs"][0]["long_short"] == ["A", "B"]
    assert r["holdout"]["sharpe"] > 1
    pure = np.exp(np.column_stack([np.cumsum(rng.normal(0, 0.02, T)) for _ in range(6)])) * 100
    assert longshort.walk_forward("pairs", pure, ts, _ls_setup(6))["verdict"]["label"] != "robust"
    json.dumps(r)


def test_stat_arb_finds_planted_reversal_and_rejects_noise():
    from trading_ai.lab import longshort

    rng = np.random.default_rng(1)
    T = 900
    ts = np.arange(T) * 86400.0
    noise = 100 * np.cumprod(1 + rng.normal(0, 0.02, (T, 6)), axis=0)
    assert longshort.walk_forward("stat_arb", noise, ts, _ls_setup(6))["verdict"]["label"] != "robust"
    e = rng.normal(0, 0.02, (T, 6))
    r = e.copy()
    r[1:] -= 0.4 * (e[:-1] - e[:-1].mean(axis=1, keepdims=True))
    out = longshort.walk_forward("stat_arb", 100 * np.cumprod(1 + r, axis=0), ts, _ls_setup(6))
    assert out["verdict"]["label"] == "robust"
    assert out["final_params"]["lookback"] == 1
    # costs are charged: doubling them lowers the result
    cc = {c["cost_multiple"]: c["return"] for c in out["cost_check"]}
    assert cc[0.0] > cc[1.0] > cc[2.0]


def test_long_short_weights_do_not_look_ahead():
    from trading_ai.lab import longshort

    rng = np.random.default_rng(3)
    px = 100 * np.cumprod(1 + rng.normal(0, 0.02, (300, 5)), axis=0)
    rets = np.vstack([np.zeros((1, 5)), px[1:] / px[:-1] - 1])
    later = px.copy()
    later[200:] *= 1.5
    rets2 = np.vstack([np.zeros((1, 5)), later[1:] / later[:-1] - 1])
    w1 = longshort.stat_arb_weights(rets, 30, 300, 5, 1)
    w2 = longshort.stat_arb_weights(rets2, 30, 300, 5, 1)
    assert np.allclose(w1[:200], w2[:200])
    pairs, _ = longshort.select_pairs(np.log(px), 0, 150)
    p = [longshort.Pair(0, 1, 0.0, 1.0, 0.0, 0.05, -5.0, 3.0)]
    a = longshort.pair_weights(np.log(px), p, 150, 300, 2.0, 0.5)
    b = longshort.pair_weights(np.log(later), p, 150, 300, 2.0, 0.5)
    assert np.allclose(a[:200], b[:200])
    assert isinstance(pairs, list)


def test_long_short_refuses_india():
    from trading_ai.lab import longshort
    from trading_ai.lab.data import LabError

    with pytest.raises(LabError, match="short overnight"):
        longshort.setup_for("in", ("NSE:TCS", "NSE:INFY"), 248.0, 10.0)


def test_pbo_with_equally_good_settings_is_not_overfitting():
    from trading_ai.lab.overfit import verdict

    v = verdict(is_sharpe=2.0, oos_sharpe=1.8, hold_is_sharpe=0.0, hold_oos_sharpe=0.0, oos_trades=40, min_trades=4,
                oos_bars=500, pbo=0.6, pbo_loss=0.0, dsr=0.99)
    assert v["label"] == "robust"
    v = verdict(is_sharpe=2.0, oos_sharpe=1.8, hold_is_sharpe=0.0, hold_oos_sharpe=0.0, oos_trades=40, min_trades=4,
                oos_bars=500, pbo=0.6, pbo_loss=0.5, dsr=0.99)
    assert v["label"] != "robust"

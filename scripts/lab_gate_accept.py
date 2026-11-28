"""Acceptance test of the Lab gate (src/trading_ai/lab/gate.py) before any of it is wired to trading.

    .venv/Scripts/python scripts/lab_gate_accept.py [noise_seeds=200] [planted_seeds=20]

The Lab sees the first part of each series; the gate then runs the frozen finding on the next 120 bars, which
the Lab never saw. Seeds are fresh (not the ones the label rule was checked on). Targets from
docs/LAB_GATE_EVAL.md: at most 1 confirmed finding per 1000 noise runs; the planted pair and the planted
reversal confirmed in at least 14 of 20 seeds; the planted trend in at least 10 of 20.
"""
import sys
import time
from collections import Counter, defaultdict

import numpy as np

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from tests.test_lab import setup_for, walk  # noqa: E402

from trading_ai.lab import gate, tuning  # noqa: E402
from trading_ai.lab import longshort as L  # noqa: E402
from trading_ai.lab.strategies import LAB_STRATEGIES  # noqa: E402
from trading_ai.risk.limits import load_limits  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402

NOISE = int(sys.argv[1]) if len(sys.argv) > 1 else 200
PLANTED = int(sys.argv[2]) if len(sys.argv) > 2 else 20
FWD = gate.CHECKPOINTS[-1]
FAMILIES = gate.MIN_FAMILIES
limits = load_limits(ROOT / "config" / "risk_limits.yaml")[0]
counts: dict[str, Counter] = defaultdict(Counter)
notes: list[str] = []


def cut(c: Candles, n: int) -> Candles:
    return Candles(c.ts[:n], c.open[:n], c.high[:n], c.low[:n], c.close[:n], c.volume[:n])


def judge(group: str, result: dict, forward) -> None:
    """forward(end) -> gate.Forward over lab_end..end-1."""
    c = counts[group]
    c["runs"] += 1
    if result["verdict"]["label"] == "robust":
        c["robust"] += 1
    cand = gate.candidate(result, FAMILIES)
    if not cand["ok"]:
        return
    c["candidate"] += 1
    passed = {}
    for k in gate.CHECKPOINTS:
        chk = gate.check(forward(k))
        passed[k] = chk["pass"]
        if chk["pass"]:
            break
    st = gate.state_after(FWD, passed)
    c[st] += 1
    if st == "confirmed":
        c[f"confirmed@{max(passed)}"] += 1


def single(group: str, cls, full: dict[str, Candles], n_lab: int) -> None:
    lab = {k: cut(v, n_lab) for k, v in full.items()}
    s = setup_for(lab, limits)
    r = tuning.walk_forward(cls, lab, s, folds=4)
    strat = cls(r["final_params"])
    judge(group, r, lambda k: gate.forward_single(strat, full, s, n_lab, n_lab + k))


def longshort(group: str, kind: str, px: np.ndarray, n_lab: int) -> None:
    ts = np.arange(len(px)) * 86400.0
    st = L.setup_for("us", tuple("ABCDEF"[:px.shape[1]]), 252, 3.0)
    r = L.walk_forward(kind, px[:n_lab], ts[:n_lab], st)
    judge(group, r, lambda k: gate.forward_longshort(kind, r["final_params"], px, ts, st, n_lab, n_lab + k))


t0 = time.time()
for seed in range(20_000, 20_000 + NOISE):
    full = {"A": walk(700 + FWD, seed), "B": walk(700 + FWD, 50_000 + seed)}
    for name, cls in LAB_STRATEGIES.items():
        single(f"noise {name}", cls, full, 700)
    rng = np.random.default_rng(seed)
    T = 900 + FWD
    px = np.exp(np.column_stack([np.cumsum(rng.normal(0, 0.02, T)) for _ in range(6)])) * 100
    longshort("noise pairs", "pairs", px, 900)
    longshort("noise stat_arb", "stat_arb", px, 900)
print(f"noise: {NOISE} seeds in {time.time() - t0:.0f}s", flush=True)

t1 = time.time()
for seed in range(30_000, 30_000 + PLANTED):
    full = {"A": walk(700 + FWD, seed, regime=90), "B": walk(700 + FWD, 50_000 + seed, regime=110, drift=0.0035)}
    for name in ("ma_crossover", "trend_following"):
        single(f"planted trend {name}", LAB_STRATEGIES[name], full, 700)
    rng = np.random.default_rng(seed)
    T = 900 + FWD
    b = np.cumsum(rng.normal(0, 0.02, T))
    sp = np.zeros(T)
    for t in range(1, T):
        sp[t] = 0.85 * sp[t - 1] + rng.normal(0, 0.02)
    noise = [np.cumsum(rng.normal(0, 0.02, T)) for _ in range(4)]
    longshort("planted pair", "pairs", np.exp(np.column_stack([0.1 + b + sp, b, *noise])) * 100, 900)
    e = rng.normal(0, 0.02, (T, 6))
    r = e.copy()
    r[1:] -= 0.4 * (e[:-1] - e[:-1].mean(axis=1, keepdims=True))
    longshort("planted reversal", "stat_arb", 100 * np.cumprod(1 + r, axis=0), 900)
print(f"planted: {PLANTED} seeds in {time.time() - t1:.0f}s", flush=True)

keys = ["runs", "robust", "candidate", "confirmed", "expired"] + [f"confirmed@{k}" for k in gate.CHECKPOINTS]
for g in sorted(counts):
    print(g.ljust(32), "  ".join(f"{k}={counts[g][k]}" for k in keys))
noise_conf = sum(v["confirmed"] for g, v in counts.items() if g.startswith("noise"))
noise_runs = sum(v["runs"] for g, v in counts.items() if g.startswith("noise"))
print(f"noise confirmed: {noise_conf} / {noise_runs}")

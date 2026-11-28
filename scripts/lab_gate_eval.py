"""Noise calibration of the Strategy Lab verdict: how often pure random walks are labelled "robust".

    .venv/Scripts/python scripts/lab_gate_eval.py [seeds=200]

Runs every lab tool (ma_crossover, trend_following, mean_reversion on 2 symbols x 700 daily bars; pairs and
stat_arb on 6 symbols x 900 bars) on N noise seeds and counts the labels, including passes that relied on
the "all settings worked about equally well" PBO excuse. Results: docs/LAB_GATE_EVAL.md.
"""
import sys
import time
from collections import Counter

import numpy as np

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from tests.test_lab import setup_for, walk  # noqa: E402

from trading_ai.lab import longshort as L  # noqa: E402
from trading_ai.lab import overfit, tuning  # noqa: E402
from trading_ai.lab.strategies import LAB_STRATEGIES  # noqa: E402
from trading_ai.risk.limits import load_limits  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
limits = load_limits(ROOT / "config" / "risk_limits.yaml")[0]
stats: dict[str, Counter] = {}
relaxed_hits: list[tuple] = []


def rec(name, r, seed):
    lab = r["verdict"]["label"]
    pbo = r.get("pbo")
    if isinstance(pbo, dict):
        pbo_v, loss = pbo.get("pbo"), pbo.get("oos_loss_rate")
    else:
        pbo_v, loss = pbo, r.get("pbo_loss")
    c = stats.setdefault(name, Counter())
    c[lab] += 1
    if lab == overfit.ROBUST:
        if pbo_v is not None and pbo_v > overfit.ROBUST_PBO:
            c["robust ONLY via pbo_loss"] += 1
            relaxed_hits.append((name, seed, pbo_v, loss))


t0 = time.time()
for seed in range(N):
    c = {"A": walk(700, seed), "B": walk(700, 1000 + seed)}
    s = setup_for(c, limits)
    for name, cls in LAB_STRATEGIES.items():
        rec(name, tuning.walk_forward(cls, c, s, folds=4), seed)
    rng = np.random.default_rng(5000 + seed)
    T = 900
    ts = np.arange(T) * 86400.0
    px = np.exp(np.column_stack([np.cumsum(rng.normal(0, 0.02, T)) for _ in range(6)])) * 100
    st = L.setup_for("us", ("A", "B", "C", "D", "E", "F"), 252, 3.0)
    rec("pairs", L.walk_forward("pairs", px, ts, st), seed)
    rec("stat_arb", L.walk_forward("stat_arb", px, ts, st), seed)
print(f"{N} noise seeds in {time.time() - t0:.0f}s")
for k, v in stats.items():
    print(k, dict(v))
print("robust only because of the relaxation:", relaxed_hits)

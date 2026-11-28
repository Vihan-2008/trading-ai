"""Trend following: fixed-window volatility (current) vs exponentially weighted volatility (candidate).

    .venv/Scripts/python scripts/vol_estimator_eval.py               # daily candles from DATABASE_URL
    .venv/Scripts/python scripts/vol_estimator_eval.py --json FILE   # or a {symbol: [[ts,o,h,l,c,v], ...]} dump

Read-only. The idea came from gs-quant's `exponential_volatility`. The decision rule was fixed before any
result was seen (docs/STRATEGY_EVAL.md, "Volatility estimator"):
  * Same Lab walk-forward, grid, costs (fee schedule) and daily bars; the only change is how volatility is
    measured: EWMA of squared log returns with span = vol_lookback (same centre of mass as the window).
  * Evidence: the untouched final hold-out (last 20%) and the stitched out-of-sample folds, after costs, for every
    crypto and US symbol with >= 250 daily bars alone, plus the Lab's own baskets (each market's top 8).
  * Adopt only if EWMA beats the current hold-out Sharpe in >= 60% of symbols AND a one-sided paired sign test
    gives p < 0.05 AND it does not lose on both Lab baskets.
Do not re-run with other spans or decays to rescue a rejected result: that is the overfitting this guards against.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.lab.data import BARS_PER_YEAR, align_days, cost_bps  # noqa: E402
from trading_ai.lab.sim import Setup, lab_limits  # noqa: E402
from trading_ai.lab.tuning import walk_forward  # noqa: E402
from trading_ai.markets.fees import load_fee_schedules  # noqa: E402
from trading_ai.risk.limits import load_limits  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402
from trading_ai.strategies.indicators import ema, log_returns  # noqa: E402
from trading_ai.strategies.trend import TrendFollowing  # noqa: E402

MIN_BARS = 250


def ewma_vol(close: np.ndarray, span: int, bars_per_year: float) -> np.ndarray:
    """Annualized EWMA volatility, seeded on the first `span` returns (NaN before, like the fixed window)."""
    r = log_returns(close)
    a = 2.0 / (span + 1.0)
    out = np.full(len(close), np.nan)
    if len(close) <= span:
        return out
    v = float(np.mean(r[1:span + 1] ** 2))
    out[span] = v
    for i in range(span + 1, len(close)):
        v = (1 - a) * v + a * r[i] ** 2
        out[i] = v
    return np.sqrt(out) * math.sqrt(bars_per_year)


class TrendEWMA(TrendFollowing):
    """Evaluation-only variant. Not registered and not a Lab tool."""

    name = "trend_following_ewma"

    def _weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        p = self.params
        fast, slow = ema(c.close, p["fast_ema"]), ema(c.close, p["slow_ema"])
        vol = ewma_vol(c.close, int(p["vol_lookback"]), bars_per_year)
        on = (fast > slow) & (c.close > slow)
        with np.errstate(divide="ignore", invalid="ignore"):
            size = np.where(vol > 0, p["target_ann_vol"] / vol, 0.0)
        return np.where(on, np.minimum(size, p["max_weight"]), 0.0)


def market(sym: str) -> str:
    return "us" if sym.startswith("US:") else "in" if sym.startswith("IN:") else "crypto"


def from_json(path: Path) -> dict[str, Candles]:
    out = {}
    for sym, rows in json.loads(path.read_text()).items():
        a = np.array(rows, dtype=float)
        out[sym] = Candles(a[:, 0], a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5])
    return out


async def from_db() -> dict[str, Candles]:
    from trading_ai.core.db import make_engine, make_session_factory
    from trading_ai.core.settings import Settings
    from trading_ai.lab.data import load_daily, symbols_with_history

    engine = make_engine(Settings().database_url)
    sf = make_session_factory(engine)
    async with sf() as s:
        have = await symbols_with_history(s, MIN_BARS)
        out = await load_daily(s, [sym for m in ("crypto", "us") for sym, _ in have[m]])
    await engine.dispose()
    return out


def compare(data: dict[str, Candles], syms: list[str], limits: Any, fees: Any) -> dict[str, dict[str, Any]]:
    m = market(syms[0])
    _, c = align_days({s: data[s] for s in syms})
    setup = Setup(m, tuple(sorted(c)), BARS_PER_YEAR[m], cost_bps(m, fees), lab_limits(limits, len(c)))
    out = {}
    for cls in (TrendFollowing, TrendEWMA):
        r = walk_forward(cls, c, setup)
        out[cls.name] = {"oos_sharpe": r["out_of_sample"]["sharpe"], "hold_sharpe": r["holdout"]["sharpe"],
                         "hold_return": r["holdout"]["return"], "label": r["verdict"]["label"]}
    return out


def sign_p(wins: int, n: int) -> float:
    """One-sided P(X >= wins) for a fair coin."""
    return sum(math.comb(n, k) for k in range(wins, n + 1)) / 2 ** n if n else 1.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    data = from_json(args.json) if args.json else asyncio.run(from_db())
    limits = load_limits(ROOT / "config" / "risk_limits.yaml")[0]
    fees = load_fee_schedules(ROOT / "config" / "fee_schedules.yaml")
    cur, cand = TrendFollowing.name, TrendEWMA.name

    by_mkt: dict[str, list[tuple[int, str]]] = {}
    for s, c in data.items():
        if market(s) in ("crypto", "us") and len(c) >= MIN_BARS:
            by_mkt.setdefault(market(s), []).append((len(c), s))

    print(f"{'symbol':12} {'hold-out Sharpe: fixed':>22} {'ewma':>7} {'walk-forward: fixed':>20} {'ewma':>7}", flush=True)
    diffs, oos = [], []
    for s in sorted(s for lst in by_mkt.values() for _, s in lst):
        try:
            r = compare(data, [s], limits, fees)
        except Exception as e:  # noqa: BLE001 - a symbol the Lab cannot test is skipped, not fatal
            print(f"{s:12} skipped: {e}", flush=True)
            continue
        a, b = r[cur], r[cand]
        print(f"{s:12} {a['hold_sharpe']!s:>22} {b['hold_sharpe']!s:>7} {a['oos_sharpe']!s:>20} "
              f"{b['oos_sharpe']!s:>7}", flush=True)
        if None not in (a["hold_sharpe"], b["hold_sharpe"]) and a["hold_sharpe"] != b["hold_sharpe"]:
            diffs.append(b["hold_sharpe"] - a["hold_sharpe"])
        if None not in (a["oos_sharpe"], b["oos_sharpe"]) and a["oos_sharpe"] != b["oos_sharpe"]:
            oos.append(b["oos_sharpe"] - a["oos_sharpe"])
    wins, owins = sum(d > 0 for d in diffs), sum(d > 0 for d in oos)
    print(f"\nhold-out: EWMA better in {wins}/{len(diffs)} (ties left out), mean {np.mean(diffs):+.3f}, "
          f"median {np.median(diffs):+.3f}, sign test p={sign_p(wins, len(diffs)):.3f}")
    print(f"walk-forward: EWMA better in {owins}/{len(oos)}, mean {np.mean(oos):+.3f}, "
          f"sign test p={sign_p(owins, len(oos)):.3f}")

    basket_losses = 0
    for m, lst in sorted(by_mkt.items()):
        top = sorted(s for _, s in sorted(lst, key=lambda x: (-x[0], x[1]))[:8])
        try:
            r = compare(data, top, limits, fees)
        except Exception as e:  # noqa: BLE001
            print(f"\nLab basket {m}: skipped: {e}")
            continue
        print(f"\nLab basket {m}: {', '.join(top)}")
        for k in (cur, cand):
            print(f"  {k:22} {r[k]}")
        basket_losses += r[cand]["hold_sharpe"] < r[cur]["hold_sharpe"]
    adopt = (bool(diffs) and wins >= 0.6 * len(diffs) and sign_p(wins, len(diffs)) < 0.05
             and basket_losses < len(by_mkt))
    print("\nDECISION:", "ADOPT as a Lab candidate" if adopt else "REJECT: keep the fixed-window volatility")


if __name__ == "__main__":
    main()

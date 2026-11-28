"""Out-of-sample replay of trading configurations on Kraken Q1-2026 hourly candles, after costs.

    .venv/Scripts/python scripts/replay_eval.py [--interval 60]

Chronological split per symbol: first 60% = design period (choose rules here), last 40% = held out
(report only). Costs: Kraken Tier-1 taker 80 bps per side + 2 bps slippage per side (app defaults).
Shorts: the "+ shorts" variants also trade the mirrored short setups, paying the proposed crypto borrow rate
(4400 bps a year, charged for the hours held) and a 2 bps open fee. A market ships with shorts enabled only if the
short trades on their own are positive after all costs on the held-out period.
Writes data/replay/results_<interval>m.json.
"""

from __future__ import annotations

import csv
import io
import json
import sys
import time
import zipfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.evaluation.replay import replay  # noqa: E402
from trading_ai.modes.config import TradingConfig  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402

ZIP = ROOT / "data" / "kraken_bulk" / "Kraken_OHLCVT_2026Q1.zip"
PAIRS = {"BTC/USD": "XBTUSD", "ETH/USD": "ETHUSD", "SOL/USD": "SOLUSD"}
CRYPTO_SHORT = {"borrow_bps_per_year": 4400.0, "open_fee_bps": 2.0}


def load(pair: str, interval: int) -> Candles:
    with zipfile.ZipFile(ZIP) as z:
        name = next(n for n in z.namelist() if n.endswith(f"{pair}_{interval}.csv"))
        rows = list(csv.reader(io.TextIOWrapper(z.open(name), "utf-8")))
    a = np.array([[float(x) for x in r[:6]] for r in rows])
    a = a[np.argsort(a[:, 0])]
    return Candles(a[:, 0], a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5])


def run(interval: int, fee_bps: float = 80, slip_bps: float = 2) -> dict:
    wide = TradingConfig(symbols=["X"], exits={"stop_atr_mult": 3.0, "target_r": 2.0, "max_hold_hours": 72})
    variants: dict[str, tuple[TradingConfig, float, dict[str, float] | None]] = {
        "no cost gate (previous default)": (TradingConfig(symbols=["X"]), 0.0, None),
        "cost_gate_3x (new default)": (TradingConfig(symbols=["X"]), 3.0, None),
        "cost_gate_2x": (TradingConfig(symbols=["X"]), 2.0, None),
        "wider_3atr_2R_cost_gate_3x": (wide, 3.0, None),
        "cost_gate_3x + shorts": (TradingConfig(symbols=["X"]), 3.0, CRYPTO_SHORT),
        "no cost gate + shorts": (TradingConfig(symbols=["X"]), 0.0, CRYPTO_SHORT),
        "wider_3atr_2R_cost_gate_3x + shorts": (wide, 3.0, CRYPTO_SHORT),
    }
    out: dict = {"interval_min": interval, "fee_bps_per_side": fee_bps, "slippage_bps_per_side": slip_bps,
                 "split": "chronological per symbol: first 60% design, last 40% held out", "results": {}}
    for label, (cfg, gate, short) in variants.items():
        per_period: dict = {"design": [], "holdout": []}
        for sym, pair in PAIRS.items():
            c = load(pair, interval)
            cut = int(len(c) * 0.6)
            for period, (lo, hi) in {"design": (200, cut), "holdout": (cut, len(c))}.items():
                r = replay(sym, c, cfg, fee_bps=fee_bps, slip_bps=slip_bps, min_reward_cost_ratio=gate, start=lo,
                           end=hi, short=short)
                per_period[period].append(r)
        res = {}
        for period, rs in per_period.items():
            from trading_ai.evaluation.replay import ReplayResult

            merged = ReplayResult(trades=sorted([t for r in rs for t in r.trades], key=lambda t: t.entry_ts),
                                  skipped_by_cost_gate=sum(r.skipped_by_cost_gate for r in rs))
            res[period] = merged.metrics(cost_rt=2 * (fee_bps + slip_bps) / 1e4)
            if short is not None:  # the short trades judged on their own
                res[period + ":short_only"] = merged.only("short").metrics(cost_rt=2 * (fee_bps + slip_bps) / 1e4)
        out["results"][label] = res
        print(label)
        for period in res:
            m = res[period]
            print(f"  {period:18} trades={m.get('trades')} win={m.get('win_rate', 0):.2f} "
                  f"mean_net={m.get('mean_net_per_trade', 0):+.4f} gross={m.get('mean_gross_per_trade', 0):+.4f} "
                  f"equity={m.get('equity_return', 0):+.4f} maxDD={m.get('max_drawdown', 0):.4f} "
                  f"gated={m.get('skipped_by_cost_gate')}")
    return out


if __name__ == "__main__":
    interval = int(sys.argv[sys.argv.index("--interval") + 1]) if "--interval" in sys.argv else 60
    t0 = time.time()
    result = run(interval)
    result["runtime_s"] = round(time.time() - t0, 1)
    dest = ROOT / "data" / "replay"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"results_{interval}m.json").write_text(json.dumps(result, indent=2))
    print(f"wrote {dest / f'results_{interval}m.json'} in {result['runtime_s']}s")

"""Backtest the live BTC/ETH trend strategy against churn-reducing challengers, on Kraken's official OHLCVT files.

Data rules:
  * reads only from the quarterly ZIPs in data/kraken_bulk/ (official Kraken OHLCVT, verified by CRC);
  * every row at or after 2026-08-11 00:00 UTC is dropped before anything is computed: the 90-day holdout is never
    loaded, so nothing can be tuned against it;
  * BTC/USD and ETH/USD only, the live strategy's universe. Both traded throughout, so survivorship does not apply
    here. (Multi-market research must select markets by the liquidity known at each historical time.)

Variants (none changes the live strategy):
  A  current: 5-minute bars, live parameters, 2% rebalance threshold
  B  5-minute bars, 10% rebalance threshold (hysteresis)
  C  1-hour bars, live parameters, 2% threshold
  D  1-hour bars, 10% threshold
  E  1-hour bars, 10% threshold, plus a 6-hour cooldown between on/off flips
Costs: taker fee 80 bps (Tier 1, simulated 30-day volume stays far below the next tier), 2 bps extra slippage, as live.
A is also run at the old 26 bps to show the fee effect.
"""

from __future__ import annotations

import calendar
import csv
import io
import json
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.backtest.engine import BacktestParams, load_simulation_limits, run_backtest  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402
from trading_ai.strategies.trend import TrendFollowing  # noqa: E402

BULK = ROOT / "data" / "kraken_bulk"
CUTOFF = calendar.timegm(time.strptime("2026-08-11", "%Y-%m-%d"))  # first holdout second; excluded
PAIRS = {"BTC/USD": "XBTUSD", "ETH/USD": "ETHUSD"}
LIVE_PARAMS = TrendFollowing.default_params()
BARS_PER_YEAR = {5: 365 * 24 * 12, 60: 365 * 24}


def load(pair: str, minutes: int) -> Candles:
    rows: dict[float, list[float]] = {}
    for zpath in sorted(BULK.glob("Kraken_OHLCVT_2026Q*.zip")):
        with zipfile.ZipFile(zpath) as z:
            name = f"{pair}_{minutes}.csv"
            if name not in z.namelist():
                continue
            for r in csv.reader(io.TextIOWrapper(z.open(name), encoding="utf-8")):
                ts = float(r[0])
                if ts >= CUTOFF:
                    continue  # holdout data is never kept
                rows[ts] = [float(x) for x in r[1:6]]
    ts_sorted = sorted(rows)
    arr = np.array([rows[t] for t in ts_sorted]) if ts_sorted else np.zeros((0, 5))
    return Candles(np.array(ts_sorted), arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4])


class Cooldown(TrendFollowing):
    """Live trend signal, but an on/off flip is held for at least `hold_bars` before the next flip."""

    name = "trend_following_cooldown"

    def __init__(self, params: dict[str, Any] | None = None, hold_bars: int = 6) -> None:
        super().__init__(params)
        self.hold_bars = hold_bars

    def target_weights(self, c: Candles, bars_per_year: float) -> np.ndarray:
        base = super().target_weights(c, bars_per_year)
        out = base.copy()
        on = base[0] > 0
        last_flip = -10**9
        for i in range(len(base)):
            want_on = base[i] > 0
            if want_on != on and i - last_flip >= self.hold_bars:
                on, last_flip = want_on, i
            out[i] = base[i] if on and base[i] > 0 else (out[i - 1] if on and i > 0 else 0.0)
        return out


def run(name: str, strategy: TrendFollowing, minutes: int, threshold: float, fee_bps: float,
        data: dict[int, dict[str, Candles]], limits: Any) -> dict[str, Any]:
    bp = BacktestParams(starting_cash=10_000.0, fee_bps=fee_bps, slippage_bps=2.0, rebalance_threshold=threshold,
                        bars_per_year=BARS_PER_YEAR[minutes])
    res = run_backtest(strategy, data[minutes], limits, bp)
    days = (res.ts[-1] - res.ts[0]) / 86400 if len(res.ts) > 1 else 0
    net = float(res.equity[-1] - 10_000.0)
    return {
        "variant": name, "bars": f"{minutes}m", "rebalance_threshold": threshold, "fee_bps": fee_bps,
        "days": round(days, 1), "trades": res.n_trades, "trades_per_day": round(res.n_trades / days, 2) if days else None,
        "fees": round(res.fees, 2), "net_pnl": round(net, 2), "pnl_before_fees": round(net + res.fees, 2),
        "net_return_pct": round(net / 100, 2), "max_drawdown": res.metrics.get("max_drawdown"),
        "sharpe": res.metrics.get("sharpe"),
    }


def benchmarks(btc: Candles, fee_bps: float = 80.0, slippage_bps: float = 2.0) -> list[dict[str, Any]]:
    """Reference points on the same window: no trading at all, and buying BTC at the first close and holding it.
    Buy-and-hold pays one entry cost; the value is marked at the last close (an exit would cost the same again).
    The 25% row matches the strategy's maximum weight per market, so it is the like-for-like exposure."""
    cost = (fee_bps + slippage_bps) / 10_000
    first, last = float(btc.close[0]), float(btc.close[-1])
    days = round((btc.ts[-1] - btc.ts[0]) / 86400, 1)
    out: list[dict[str, Any]] = [{"variant": "Benchmark: no trading (hold cash)", "days": days, "trades": 0,
                                  "fees": 0.0, "net_pnl": 0.0, "net_return_pct": 0.0}]
    for weight in (1.0, 0.25):
        invested = 10_000.0 * weight
        fee = invested * cost
        units = (invested - fee) / first
        net = units * last + (10_000.0 - invested) - 10_000.0
        out.append({"variant": f"Benchmark: BTC buy-and-hold, {int(weight * 100)}% of cash", "days": days,
                    "trades": 1, "fees": round(fee, 2), "net_pnl": round(net, 2),
                    "net_return_pct": round(net / 100, 2), "btc_first_close": first, "btc_last_close": last})
    return out


CAVEAT = ("One quarter (90 days) of one market regime cannot prove or disprove a strategy. These results only show how "
          "the variants behaved in Q1 2026; they are not evidence of future performance in either direction.")


def main() -> None:
    limits = load_simulation_limits(ROOT / "config" / "risk_limits.yaml")
    data = {m: {sym: load(pair, m) for sym, pair in PAIRS.items()} for m in (5, 60)}
    for m, d in data.items():
        for sym, c in d.items():
            first = time.strftime("%Y-%m-%d", time.gmtime(c.ts[0])) if len(c) else "-"
            last = time.strftime("%Y-%m-%d %H:%M", time.gmtime(c.ts[-1])) if len(c) else "-"
            print(f"data {sym} {m}m: {len(c)} bars, {first} .. {last} UTC (cutoff before 2026-08-11)")
            assert len(c) == 0 or c.ts[-1] < CUTOFF
    variants = [
        ("A current (26 bps, old fee)", TrendFollowing(LIVE_PARAMS), 5, 0.02, 26.0),
        ("A current (80 bps)", TrendFollowing(LIVE_PARAMS), 5, 0.02, 80.0),
        ("B 5m + 10% band", TrendFollowing(LIVE_PARAMS), 5, 0.10, 80.0),
        ("C 1h bars", TrendFollowing(LIVE_PARAMS), 60, 0.02, 80.0),
        ("D 1h + 10% band", TrendFollowing(LIVE_PARAMS), 60, 0.10, 80.0),
        ("E 1h + 10% band + 6h cooldown", Cooldown(LIVE_PARAMS, hold_bars=6), 60, 0.10, 80.0),
    ]
    results = [run(n, s, m, t, f, data, limits) for n, s, m, t, f in variants]
    bench = benchmarks(data[60]["BTC/USD"])
    out = ROOT / "data" / "challenger_backtest.json"
    out.write_text(json.dumps({"cutoff_utc": "2026-08-11T00:00:00Z (excluded)", "params": LIVE_PARAMS,
                               "results": results, "benchmarks": bench, "caveat": CAVEAT}, indent=2),
                   encoding="utf-8")
    for r in results + bench:
        print(json.dumps(r))
    print(CAVEAT)
    print(f"written {out}")


if __name__ == "__main__":
    main()

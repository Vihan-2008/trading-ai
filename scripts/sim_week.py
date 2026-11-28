"""What could $20 earn in one week? Historical simulation of the three setups, after costs.

    .venv/Scripts/python scripts/sim_week.py [--capital 20]

Investing : buy BTC 60% / ETH 40% (the default allocation) at the start of the week, keep the 5% cash
            reserve, hold 7 days. Every rolling 7-day window of Kraken daily candles (public OHLC, ~720 days).
Trading   : the app's rules strategy (1h setups, 3x cost gate, 2 ATR stop, 2R target, 48 h max hold)
            replayed on Kraken Q1-2026 hourly candles for BTC/ETH/SOL; trades grouped into calendar weeks.
            Sizing as live: risk 0.5% of equity per trade incl. round-trip costs, max 20% of equity per position.
Both      : 50/50 split of the capital between the two.
Costs     : Kraken Tier-1 taker 0.80% + 0.02% slippage per side (the app's settings).
These are past outcomes, not predictions.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from replay_eval import PAIRS, load  # noqa: E402

from trading_ai.evaluation.replay import replay  # noqa: E402
from trading_ai.modes.config import TradingConfig  # noqa: E402

FEE, SLIP = 0.0080, 0.0002
SIDE = FEE + SLIP


def daily(pair: str) -> tuple[np.ndarray, np.ndarray]:
    r = httpx.get("https://api.kraken.com/0/public/OHLC", params={"pair": pair, "interval": 1440}, timeout=30).json()
    rows = next(v for k, v in r["result"].items() if k != "last")
    a = np.array([[float(x[0]), float(x[4])] for x in rows])
    return a[:-1, 0], a[:-1, 1]  # drop the unfinished day


def pct(x: np.ndarray, q: float) -> float:
    return float(np.percentile(x, q))


def summarize(weekly_ret: np.ndarray, capital: float) -> dict[str, float]:
    pnl = weekly_ret * capital
    return {"weeks": int(len(pnl)), "mean_$": float(pnl.mean()), "median_$": float(np.median(pnl)),
            "p5_$": pct(pnl, 5), "p95_$": pct(pnl, 95), "worst_$": float(pnl.min()), "best_$": float(pnl.max()),
            "share_of_weeks_positive": float((pnl > 0).mean())}


def investing_weeks() -> np.ndarray:
    ts_b, btc = daily("XBTUSD")
    ts_e, eth = daily("ETHUSD")
    common = np.intersect1d(ts_b, ts_e)
    btc = btc[np.isin(ts_b, common)]
    eth = eth[np.isin(ts_e, common)]
    out = []
    for i in range(len(common) - 7):
        invest = 0.95  # 5% cash reserve kept
        # buy at the close of day i (taker + slippage), mark at day i+7 close net of the cost to sell
        gross = 0.6 * btc[i + 7] / btc[i] + 0.4 * eth[i + 7] / eth[i]
        value = invest / (1 + SIDE) * gross * (1 - SIDE)
        out.append(value + (1 - invest) - 1)
    return np.array(out)


def investing_weeks_hold_value() -> np.ndarray:
    """Same, but the week ends still invested (no selling cost), which is how a long-term book is valued."""
    ts_b, btc = daily("XBTUSD")
    ts_e, eth = daily("ETHUSD")
    common = np.intersect1d(ts_b, ts_e)
    btc, eth = btc[np.isin(ts_b, common)], eth[np.isin(ts_e, common)]
    return np.array([0.95 / (1 + SIDE) * (0.6 * btc[i + 7] / btc[i] + 0.4 * eth[i + 7] / eth[i]) + 0.05 - 1
                     for i in range(len(common) - 7)])


def trading_weeks(risk: float = 0.005, max_pos: float = 0.20) -> tuple[np.ndarray, int]:
    cfg = TradingConfig(symbols=["X"])
    trades = []
    for sym, pair in PAIRS.items():
        c = load(pair, 60)
        trades += replay(sym, c, cfg, fee_bps=FEE * 1e4, slip_bps=SLIP * 1e4, min_reward_cost_ratio=3.0).trades
    if not trades:
        return np.zeros(0), 0
    t0 = min(t.entry_ts for t in trades)
    t1 = max(t.exit_ts for t in trades)
    n_weeks = int((t1 - t0) // (7 * 86400)) + 1
    weekly = np.zeros(n_weeks)
    for t in trades:
        frac = min(max_pos, risk / (t.stop_dist_pct + 2 * SIDE))
        weekly[int((t.exit_ts - t0) // (7 * 86400))] += frac * t.net
    return weekly, len(trades)


def main() -> None:
    capital = float(sys.argv[sys.argv.index("--capital") + 1]) if "--capital" in sys.argv else 20.0
    t0 = time.time()
    inv = investing_weeks_hold_value()
    inv_sold = investing_weeks()
    trd, n_trades = trading_weeks()
    k = min(len(inv), len(trd))
    rng = np.random.default_rng(7)
    # Both: pair each trading week with a random investing week (different periods; independence assumed)
    both = 0.5 * rng.choice(inv, size=4000) + 0.5 * rng.choice(trd, size=4000)
    res = {
        "capital_usd": capital,
        "costs": "Kraken Tier-1 taker 0.80% + 0.02% slippage per side",
        "constraint_found": "risk_limits.yaml min_order_notional is $20: with $20 and a 5% cash reserve the app "
                            "cannot place any order. Results below assume the minimum is lowered to Kraken's real "
                            "minimum (about $0.50 per order).",
        "investing_only (valued, still holding)": summarize(inv, capital),
        "investing_only (if sold at week end)": summarize(inv_sold, capital),
        "trading_only": summarize(trd, capital) | {"trades_in_sample": n_trades,
                                                    "avg_trades_per_week": n_trades / max(1, len(trd))},
        "both_50_50": summarize(both, capital),
        "notes": ["investing windows: every 7-day window in ~720 days of Kraken daily data",
                  f"trading weeks: {len(trd)} calendar weeks of Q1-2026 replay (BTC/ETH/SOL, rules strategy)",
                  f"both: 50/50 mix, {len(inv)}x{len(trd)} combinations resampled (periods differ)",
                  "past outcomes; crypto weekly moves are large relative to $20; not a forecast"],
        "runtime_s": round(time.time() - t0, 1),
    }
    _ = k
    out = ROOT / "data" / "replay" / f"sim_week_{int(capital)}usd.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()

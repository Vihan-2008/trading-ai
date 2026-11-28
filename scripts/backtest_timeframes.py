"""Coverage thresholds, depth, and a 1h / 4h backtest of the PROVISIONAL rules. Public Kraken data only.

Rules followed:
  * the provisional stop, target and horizon rules are NOT tuned here. They are reported as written;
  * the last 90 days are the holdout. Results are printed for the pre-holdout window and, separately, for the holdout.
    Nothing is selected on the holdout;
  * costs use the Tier 1 taker fee (0.80% per side) plus an assumed 0.05% spread, which is NOT measured historically;
  * a breakout depends on news, which cannot be reproduced historically, so breakouts are counted but flagged.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trading_ai.core.config import load_app_config  # noqa: E402
from trading_ai.marketdata import discovery  # noqa: E402
from trading_ai.marketdata.kraken import KrakenPublicClient  # noqa: E402
from trading_ai.marketdata.request_budget import PIPELINE_POLICY, SCAN  # noqa: E402
from trading_ai.pipeline import costs, strategist  # noqa: E402
from trading_ai.pipeline.scout_chart import chart  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "backtest_results.json"
TAKER = 0.0080
ASSUMED_SPREAD = 0.0005  # 0.05% of price, assumed; not measured historically
WINDOW = 80  # warm-up bars for the detectors (chart needs 60); 200 consumed the older 4h history
HOLDOUT_DAYS = 90
ORDER_NOTIONAL = 1500.0
MARKET_FLOORS = (1_000_000, 500_000, 250_000, 100_000)


def to_candles(rows: list[Any]) -> Candles:
    return Candles(
        np.array([r.ts for r in rows]), np.array([r.open for r in rows]), np.array([r.high for r in rows]),
        np.array([r.low for r in rows]), np.array([r.close for r in rows]), np.array([r.volume for r in rows]),
    )


async def history(client: KrakenPublicClient, altname: str, interval: int, days: int) -> list[Any]:
    """Page forward with `since` until the present. Kraken returns at most 720 candles per call."""
    now = time.time()
    since = now - days * 86400
    rows: dict[float, Any] = {}
    for _ in range(40):
        page = await client.ohlc(altname, interval, since=since)
        new = [r for r in page if r.ts not in rows]
        for r in new:
            rows[r.ts] = r
        if not page or page[-1].ts <= since:
            break
        since = page[-1].ts
        if now - since < interval * 60:
            break
    return [rows[k] for k in sorted(rows)]


def simulate(bars: list[Any], interval_min: int, holdout_cut: float) -> dict[str, Any]:
    """Walk the bars once. At most one open trade per symbol. Entry at the close of the signal bar (no look-ahead)."""
    trades: list[dict[str, Any]] = []
    flagged: dict[str, int] = defaultdict(int)
    detected: dict[str, int] = defaultdict(int)
    cleared: dict[str, int] = defaultdict(int)
    if len(bars) < WINDOW + 2:
        return {"bars": len(bars), "note": "not enough history"}
    closes = np.array([b.close for b in bars])
    highs = np.array([b.high for b in bars])
    lows = np.array([b.low for b in bars])
    ts = np.array([b.ts for b in bars])
    i = WINDOW
    while i < len(bars) - 1:
        window = Candles(
            ts[i - WINDOW + 1 : i + 1], closes[i - WINDOW + 1 : i + 1], highs[i - WINDOW + 1 : i + 1],
            lows[i - WINDOW + 1 : i + 1], closes[i - WINDOW + 1 : i + 1],
            np.array([b.volume for b in bars[i - WINDOW + 1 : i + 1]]),
        )
        found = chart("X", window)
        if isinstance(found, str):
            i += 1
            continue
        name = found.name
        detected[name] += 1
        if name == "volume_breakout":
            flagged[name] += 1  # the live gate needs a fresh headline; history has no headlines
        entry = float(closes[i])
        cost = 2 * TAKER * entry + ASSUMED_SPREAD * entry
        proposal, _why = strategist.propose(entry, found.atr, name, cost)
        if proposal is None:
            i += 1
            continue
        cleared[name] += 1
        stop = entry - proposal.stop_atr_multiple * proposal.atr
        target = entry + proposal.target_r * proposal.stop_atr_multiple * proposal.atr
        end_limit = min(len(bars) - 1, i + max(1, int(proposal.horizon_hours * 60 / interval_min)))
        risk_unit = proposal.stop_atr_multiple * proposal.atr
        exit_price, exit_j, reason = closes[end_limit], end_limit, "horizon"
        for j in range(i + 1, end_limit + 1):
            hit_stop = lows[j] <= stop
            hit_target = highs[j] >= target
            if hit_stop:  # both touched in one bar: the stop is assumed first (conservative)
                exit_price, exit_j, reason = stop, j, "stop"
                break
            if hit_target:
                exit_price, exit_j, reason = target, j, "target"
                break
        net_r = (exit_price - entry - cost) / risk_unit
        trades.append({"setup": name, "ts": float(ts[i]), "net_r": float(net_r), "reason": reason,
                       "holdout": float(ts[i]) >= holdout_cut})
        i = exit_j + 1  # one trade at a time per symbol
    return {"detected": dict(detected), "cleared_costs": dict(cleared), "news_flagged_breakouts": dict(flagged),
            "trades": trades}


def summarize(results: list[dict[str, Any]], want_holdout: bool) -> dict[str, Any]:
    agg: dict[str, dict[str, Any]] = {}
    for res in results:
        for name, n in res.get("detected", {}).items():
            agg.setdefault(name, {"detected": 0, "cleared": 0, "trades": []})["detected"] += n
        for name, n in res.get("cleared_costs", {}).items():
            agg.setdefault(name, {"detected": 0, "cleared": 0, "trades": []})["cleared"] += n
        for t in res.get("trades", []):
            if t["holdout"] == want_holdout:
                agg.setdefault(t["setup"], {"detected": 0, "cleared": 0, "trades": []})["trades"].append(t["net_r"])
    out = {}
    for name, v in agg.items():
        r = v["trades"]
        out[name] = {
            "detected": v["detected"], "cleared_costs": v["cleared"], "trades": len(r),
            "win_rate": round(sum(1 for x in r if x > 0) / len(r), 3) if r else None,
            "mean_net_r": round(float(np.mean(r)), 3) if r else None,
            "sum_net_r": round(float(np.sum(r)), 2) if r else 0.0,
        }
    return out


async def main() -> None:
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    budget = ROOT / "data" / "backtest_budget.db"
    client = KrakenPublicClient(budget_path=str(budget), priority=SCAN, policy=PIPELINE_POLICY)
    try:
        pairs = await client.asset_pairs()
        quote = cfg.market_data.discovery.quote.upper()
        meta = {n: m for n, m in pairs.items() if str(m.get("quote", "")).endswith(quote)}
        stats = await client.ticker_stats([str(m.get("altname", n)) for n, m in meta.items()])
        reports = [discovery.evaluate_pair(n, m, stats.get(str(m.get("altname", n))) or stats.get(n),
                                           cfg.market_data.discovery) for n, m in meta.items()]
        coverage: dict[str, Any] = {"usd_markets": len(reports)}
        # gates: status online, not stablecoin/fiat, valid ticker, spread <= 0.5%; then volume floors
        gated = [r for r in reports if r.status == "online" and r.quote_volume_24h is not None
                 and not any("stablecoin" in x or "invalid" in x for x in r.reasons)
                 and (r.spread_pct is not None and r.spread_pct <= 0.005)]
        for floor in MARKET_FLOORS:
            coverage[f"tradable_at_{floor}"] = sum(1 for r in gated if (r.quote_volume_24h or 0) >= floor)
        coverage["monitored_all_usd_with_ticker"] = sum(1 for r in reports if r.quote_volume_24h is not None)
        eligible = sorted([r for r in reports if r.eligible], key=lambda r: -(r.quote_volume_24h or 0))
        coverage["eligible_1m"] = len(eligible)
        # depth and measured slippage for the $1M set at the simulated order size
        slip: list[float] = []
        depth_ok = 0
        for r in eligible:
            try:
                bids, asks = await client.depth(r.altname, 25)
            except Exception:  # a single market failing must not stop the study
                continue
            est = costs.estimate(entry=float(asks[0][0]), bids=bids, asks=asks, order_notional=ORDER_NOTIONAL,
                                 taker_fee=TAKER)
            if not isinstance(est, str):
                depth_ok += 1
                slip.append(est.slippage_per_unit / float(asks[0][0]))
        coverage["depth_checked_1m"] = len(eligible)
        coverage["depth_sufficient_for_1500_order_1m"] = depth_ok
        coverage["median_slippage_pct_1500_order"] = round(float(np.median(slip)) * 100, 4) if slip else None
        # history for the eligible set at 1h (120 days, holdout = last 90) and 4h (120 days)
        results: dict[str, list[dict[str, Any]]] = {"1h": [], "4h": []}
        raw_cache: dict[str, dict[str, Any]] = {}
        now = time.time()
        holdout_cut = now - HOLDOUT_DAYS * 86400
        for r in eligible:
            for tf_name, interval in (("1h", 60), ("4h", 240)):
                try:
                    rows = await history(client, r.altname, interval, days=120)
                except Exception:
                    continue
                if len(rows) < WINDOW + 2:
                    continue
                raw_cache.setdefault(r.altname, {})[tf_name] = [[b.ts, b.open, b.high, b.low, b.close, b.volume] for b in rows]
                res = simulate(rows, interval, holdout_cut)
                res["symbol"] = r.altname
                res["bars"] = len(rows)
                results[tf_name].append(res)
        report = {"note_1h": "Kraken OHLC returns at most 720 newest candles: 1h = 30 days, all inside the holdout. "
                             "1h results are holdout-only and cannot be used for pre-holdout tuning.",
                  "coverage": coverage, "fee_taker": TAKER, "assumed_spread": ASSUMED_SPREAD, "window_bars": WINDOW,
                  "holdout_days": HOLDOUT_DAYS, "timeframes": {}}
        for tf_name, res_list in results.items():
            report["timeframes"][tf_name] = {
                "symbols": len(res_list),
                "bars_per_symbol_median": int(np.median([x.get("bars", 0) for x in res_list])) if res_list else 0,
                "pre_holdout": summarize(res_list, want_holdout=False),
                "holdout_report_only": summarize(res_list, want_holdout=True),
            }
        OUT.parent.mkdir(parents=True, exist_ok=True)
        (OUT.parent / "backtest_candles.json").write_text(json.dumps(raw_cache), encoding="utf-8")
        OUT.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        print(json.dumps(report["coverage"], indent=2, sort_keys=True))
        for tf_name in ("1h", "4h"):
            print(tf_name, "symbols", report["timeframes"][tf_name]["symbols"], "pre-holdout:",
                  json.dumps(report["timeframes"][tf_name]["pre_holdout"], sort_keys=True))
        print("requests used:", "see budget file", "written:", OUT)
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())

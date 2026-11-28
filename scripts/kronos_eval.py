"""Chronological walk-forward evaluation of Kronos on Kraken candles (paper research only).

Run in the Kronos venv (torch), from the repo root:

    .venv-kronos/Scripts/python scripts/kronos_eval.py --model small

Data
  1h  : data/kraken_bulk/Kraken_OHLCVT_2026Q1.zip  (XBTUSD/ETHUSD/SOLUSD _60.csv)
  4h  : Kraken public OHLC interval=240 (latest 720 bars; the Q1 file has only 540 4h rows)
  1d  : Kraken public OHLC interval=1440 (latest 720 bars)
  Only the public, unauthenticated OHLC endpoint is called. Raw responses are cached under
  <out>/raw/ and reused unless --refresh is given.

No leakage: at origin i the model sees bars [i-C+1, i] only; targets are close[i+h]; the paper
strategy enters at open[i+1]. Kronos is used zero-shot (nothing is fitted on this data), so every
origin after the first full context is out-of-sample; the cost threshold is fixed in advance.

Because Kronos's self-attention and tokenizer decoder are causal and context + max_h <= 512, one
sampled path of length max_h gives exactly the same per-step distribution as separate shorter
forecasts (verified bit-identical with a fixed seed), so h=4/12/24 share one 24-step path.

Outputs: <out>/results.json, <out>/policy.json, docs/KRONOS_EVAL.md
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import sys
import time
import urllib.request
import zipfile
import zlib
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.forecast.candles import Validated, validate_closed  # noqa: E402
from trading_ai.forecast.evaluation import (  # noqa: E402
    Costs,
    Series,
    forecast_metrics,
    origin_indices,
    parse_bulk_csv,
    parse_kraken_ohlc,
    run_book,
    trade_stats,
)
from trading_ai.forecast.kronos_runner import KronosRunner  # noqa: E402
from trading_ai.pipeline.scout_chart import atr, chart  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402

CODE_REVISION = "67b630e67f6a18c9e9be918d9b4337c960db1e9a"
MODELS = {
    "mini": {
        "model_id": "NeoQuasar/Kronos-mini",
        "model_revision": "f4e68697d9d5aed55cef5c96aabc3376bcad9f81",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-2k",
        "tokenizer_revision": "26966d0035065a0cae0ebad7af8ece35bc1fb51c",
        "max_context": 2048,
    },
    "small": {
        "model_id": "NeoQuasar/Kronos-small",
        "model_revision": "901c26c1332695a2a8f243eb2f37243a37bea320",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-base",
        "tokenizer_revision": "0e0117387f39004a9016484a186a908917e22426",
        "max_context": 512,
    },
}
ASSETS = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD"}
KRAKEN_OHLC = "https://api.kraken.com/0/public/OHLC?pair={pair}&interval={interval}"
# (interval_min, horizons, mode, context, source)
CONFIGS = [
    (60, [4, 12, 24], "trading", 488, "bulk"),
    (240, [6], "trading", 506, "api"),
    (1440, [5, 20], "investing", 256, "api"),
]
MIN_MOVE = 0.001  # 10 bps: moves smaller than this are excluded from the second hit-rate figure
SAMPLES, TEMP, TOP_P = 8, 1.0, 0.9
STRAT_H = 12
MIN_TRADES = 30


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ------------------------------------------------------------------ data
def fetch_api(pair: str, interval: int, raw_dir: Path, refresh: bool) -> tuple[Series, float]:
    raw_dir.mkdir(parents=True, exist_ok=True)
    f = raw_dir / f"{pair}_{interval}.json"
    if refresh or not f.exists():
        req = urllib.request.Request(
            KRAKEN_OHLC.format(pair=pair, interval=interval),
            headers={"User-Agent": "kronos-eval/1.0"},
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - fixed public URL
                    body = json.loads(r.read().decode())
                break
            except OSError as exc:  # URLError / connection reset: back off and retry
                if attempt == 3:
                    raise
                log(f"fetch {pair}/{interval} failed ({type(exc).__name__}); retrying")
                time.sleep(5 * (attempt + 1))
        if body.get("error"):
            raise RuntimeError(f"Kraken error for {pair}/{interval}: {body['error']}")
        body["_fetched_at"] = time.time()
        f.write_text(json.dumps(body), encoding="utf-8")
        time.sleep(1.5)  # be polite to the public endpoint
    body = json.loads(f.read_text(encoding="utf-8"))
    key = next(k for k in body["result"] if k != "last")
    return parse_kraken_ohlc(body["result"][key]), float(body["_fetched_at"])


def load_series(interval: int, source: str, pair: str, zf: zipfile.ZipFile, raw_dir: Path,
                refresh: bool) -> tuple[Validated, dict[str, Any]]:
    if source == "bulk":
        s = parse_bulk_csv(zf.read(f"{pair}_{interval}.csv").decode())
        now = float(s.ts[-1] + interval * 60)  # the archive contains closed candles only
        src = f"bulk zip {pair}_{interval}.csv"
    else:
        s, now = fetch_api(pair, interval, raw_dir, refresh)
        src = f"Kraken public OHLC interval={interval} fetched {time.strftime('%Y-%m-%d %H:%M', time.gmtime(now))}Z"
    v = validate_closed(s.ts, s.open, s.high, s.low, s.close, s.volume, interval, now, 300)
    if isinstance(v, str):
        raise RuntimeError(f"{pair}/{interval}: {v}")
    info = {
        "source": src, "rows_raw": len(s.ts), "rows_used": len(v), "gaps_dropped": v.gaps_dropped,
        "first_open_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(v.ts[0])),
        "last_open_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(v.ts[-1])),
    }
    return v, info


def ctx_at(v: Validated, i: int, c: int) -> Validated:
    sl = slice(i - c + 1, i + 1)
    step = v.interval_min * 60.0
    return Validated(v.ts[sl], v.open[sl], v.high[sl], v.low[sl], v.close[sl], v.volume[sl],
                     v.interval_min, float(v.ts[i] + step), 0)


# ------------------------------------------------------------------ forecasting with cache
def forecast_origins(runner: KronosRunner, v: Validated, origins: np.ndarray, ctx: int,
                     pred_len: int, cache: Path, tag: str, chunk: int) -> np.ndarray:
    """Sampled close paths (len(origins), SAMPLES, pred_len), cached in an .npz per tag."""
    if cache.exists():
        d = np.load(cache)
        if np.array_equal(d["origins"], origins) and d["paths"].shape[2] == pred_len:
            log(f"{tag}: cached ({len(origins)} origins)")
            return np.asarray(d["paths"])
    out = np.empty((len(origins), SAMPLES, pred_len))
    base = zlib.crc32(tag.encode())
    t0 = time.time()
    for k in range(0, len(origins), chunk):
        sel = origins[k:k + chunk]
        out[k:k + len(sel)] = runner.sample_closes(
            [ctx_at(v, int(i), ctx) for i in sel], pred_len, SAMPLES, TEMP, TOP_P,
            seed=(base + k) % (2**31 - 1),
        )
        done = k + len(sel)
        el = time.time() - t0
        log(f"{tag}: {done}/{len(origins)} origins, {el:.0f}s, eta {el / done * (len(origins) - done):.0f}s")
    np.savez_compressed(cache, origins=origins, paths=out)
    return out


# ------------------------------------------------------------------ main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=sorted(MODELS), default="small")
    ap.add_argument("--stride-1h", type=int, default=6)
    ap.add_argument("--stride-4h", type=int, default=1)
    ap.add_argument("--stride-1d", type=int, default=2)
    ap.add_argument("--out", default=str(ROOT / "data" / "kronos_eval"))
    ap.add_argument("--doc", default=str(ROOT / "docs" / "KRONOS_EVAL.md"))
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--device", default=None)
    ap.add_argument("--chunk", type=int, default=8, help="origins per model call (x8 samples)")
    ap.add_argument("--no-strategy", action="store_true")
    args = ap.parse_args()

    import torch  # type: ignore[import-not-found]

    out = Path(args.out)
    (out / "cache").mkdir(parents=True, exist_ok=True)
    m = MODELS[args.model]
    runner = KronosRunner(m["model_id"], m["model_revision"], m["tokenizer_id"],
                          m["tokenizer_revision"], CODE_REVISION, m["max_context"],
                          device=args.device, max_batch=args.chunk * SAMPLES)
    ok, why = runner.available()
    if not ok:
        raise SystemExit(f"runner unavailable: {why}")
    started = time.time()
    zf = zipfile.ZipFile(ROOT / "data" / "kraken_bulk" / "Kraken_OHLCVT_2026Q1.zip")
    strides = {60: args.stride_1h, 240: args.stride_4h, 1440: args.stride_1d}
    costs = Costs()
    metrics: list[dict[str, Any]] = []
    data_info: dict[str, Any] = {}
    series_1h: dict[str, Validated] = {}
    paths_1h: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    for interval, horizons, mode, ctx, source in CONFIGS:
        max_h = max(horizons)
        if ctx + max_h > 512 and m["max_context"] == 512:
            raise SystemExit("context + horizon must fit the 512 window for the shared-path trick")
        for asset, pair in ASSETS.items():
            v, info = load_series(interval, source, pair, zf, out / "raw", args.refresh)
            data_info[f"{asset}/{interval}"] = info
            if interval == 60:
                series_1h[asset] = v
            origins = origin_indices(len(v), ctx, max_h, strides[interval])
            tag = f"{args.model}_{asset}_{interval}_c{ctx}_h{max_h}_s{strides[interval]}"
            paths = forecast_origins(runner, v, origins, ctx, max_h, out / "cache" / f"{tag}.npz",
                                     tag, args.chunk)
            if interval == 60:
                paths_1h[asset] = (origins, paths)
            last = v.close[origins]
            for h in horizons:
                real = v.close[origins + h]
                ph = paths[:, :, h - 1]
                pred_lr = np.log(ph.mean(axis=1) / last)
                res = forecast_metrics(
                    pred_lr=pred_lr, real_lr=np.log(real / last),
                    p10=np.percentile(ph, 10, axis=1), p90=np.percentile(ph, 90, axis=1),
                    real_close=real, block=max(2, math.ceil(2 * h / strides[interval])),
                    min_move=MIN_MOVE, seed=h,
                )
                res.update(asset=asset, interval_min=interval, horizon_steps=h, mode=mode,
                           context=ctx, stride=strides[interval],
                           period=f"{info['first_open_utc']} .. {info['last_open_utc']}")
                metrics.append(res)
                log(f"{asset} {interval}m h={h}: n={res['n']} skill={res['skill']:+.3f} "
                    f"CI=[{res['skill_ci95'][0]:+.3f},{res['skill_ci95'][1]:+.3f}] "
                    f"hit={res['hit_rate']:.3f} cov={res['band_coverage_p10_p90']:.2f}")

    strategy: dict[str, Any] = {}
    if not args.no_strategy:
        strategy = run_strategy(runner, series_1h, paths_1h, out, args, costs)

    results = {
        "generated_at": time.time(),
        "generated_at_utc": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()),
        "model": {**m, "code_revision": CODE_REVISION, "name": args.model},
        "runtime": {
            "seconds": round(time.time() - started, 1), "torch": torch.__version__,
            "device": runner.resolved_device,
            "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
            "python": platform.python_version(), "precision": "fp32 (TF32 disabled)",
        },
        "settings": {
            "samples": SAMPLES, "T": TEMP, "top_p": TOP_P, "top_k": 0,
            "strides": strides, "contexts": {str(c[0]): c[3] for c in CONFIGS},
            "point_forecast": "mean of the sampled closes at step h",
            "band": "10th-90th percentile of the sampled closes at step h",
            "baseline": "last close (zero return)", "hit_rate_min_move_logret": MIN_MOVE,
            "bootstrap": "paired moving-block, 2000 resamples, block = max(2, ceil(2h/stride)) origins",
            "costs": {"fee_per_side": costs.fee_per_side, "slip_per_side": costs.slip_per_side,
                      "round_trip": costs.round_trip},
        },
        "data": data_info,
        "forecast_metrics": metrics,
        "strategy": strategy,
    }
    results["policy"] = build_policy(results)
    (out / "results.json").write_text(json.dumps(results, indent=2, default=float), encoding="utf-8")
    (out / "policy.json").write_text(json.dumps(results["policy"], indent=2), encoding="utf-8")
    Path(args.doc).parent.mkdir(parents=True, exist_ok=True)
    Path(args.doc).write_text(render_markdown(results), encoding="utf-8")
    log(f"done in {time.time() - started:.0f}s -> {out / 'results.json'}")


def run_strategy(runner: KronosRunner, series: dict[str, Validated],
                 paths_1h: dict[str, tuple[np.ndarray, np.ndarray]], out: Path,
                 args: argparse.Namespace, costs: Costs) -> dict[str, Any]:
    ctx = 488
    res: dict[str, Any] = {"assets": {}}
    pooled_all: list[dict[str, Any]] = []
    pooled_k: list[dict[str, Any]] = []
    for asset, v in series.items():
        s = Series(v.ts, v.open, v.high, v.low, v.close, v.volume)
        setups: list[tuple[int, float, str]] = []
        for i in range(ctx - 1, len(v) - 1 - 48):
            sl = slice(i - ctx + 1, i + 1)
            c = Candles(v.ts[sl], v.open[sl], v.high[sl], v.low[sl], v.close[sl], v.volume[sl])
            r = chart(asset, c)
            if not isinstance(r, str):
                setups.append((i, atr(c), r.name))
        grid_o, grid_p = paths_1h[asset]
        pos = {int(o): k for k, o in enumerate(grid_o)}
        need = np.array([i for i, _, _ in setups if i not in pos], dtype=int)
        tag = f"{args.model}_{asset}_60_c{ctx}_h{STRAT_H}_setups"
        extra = forecast_origins(runner, v, need, ctx, STRAT_H, out / "cache" / f"{tag}.npz",
                                 tag, args.chunk)
        epos = {int(o): k for k, o in enumerate(need)}
        med_ret: dict[int, float] = {}
        for i, _, _ in setups:
            p = grid_p[pos[i], :, STRAT_H - 1] if i in pos else extra[epos[i], :, STRAT_H - 1]
            med_ret[i] = float(np.median(p) / v.close[i] - 1)
        all_c = [(i, a) for i, a, _ in setups]
        k_c = [(i, a) for i, a, _ in setups if med_ret[i] > costs.round_trip]
        t_all = run_book(s, all_c, costs)
        t_k = run_book(s, k_c, costs)
        pooled_all += t_all
        pooled_k += t_k
        by_name: dict[str, int] = {}
        for _, _, n in setups:
            by_name[n] = by_name.get(n, 0) + 1
        res["assets"][asset] = {
            "setups": len(setups), "setups_by_type": by_name,
            "setups_passing_kronos_filter": len(k_c),
            "median_forecast_ret_quantiles": [float(x) for x in np.percentile(
                list(med_ret.values()), [10, 50, 90])] if med_ret else [],
            "all_setups": trade_stats(t_all, MIN_TRADES),
            "kronos_filtered": trade_stats(t_k, MIN_TRADES),
        }
        log(f"strategy {asset}: setups={len(setups)} pass={len(k_c)} trades all={len(t_all)} k={len(t_k)}")
    # pooled across assets in entry-time order (equity/drawdown assume sequential full-size trades;
    # positions in different assets can overlap in time, so these are indicative only)
    pooled_all.sort(key=lambda t: t["entry_ts"])
    pooled_k.sort(key=lambda t: t["entry_ts"])
    res["pooled"] = {"all_setups": trade_stats(pooled_all, MIN_TRADES),
                     "kronos_filtered": trade_stats(pooled_k, MIN_TRADES)}
    res["rules"] = (
        "1h candles; chart() on the last 488 closed bars at each origin; long at next bar open; "
        "stop entry-2*ATR14; target entry+2*(entry-stop); max hold 48 bars; stop assumed first "
        "if both touched in a bar; one position per asset; costs 80 bps fee + 2 bps slippage per "
        f"side; filter: median of {SAMPLES} Kronos 12h close samples / last close - 1 > "
        f"{costs.round_trip:.4f} (round-trip cost)"
    )
    return res


def build_policy(results: dict[str, Any]) -> dict[str, Any]:
    entries = []
    strat = results.get("strategy") or {}
    pooled = strat.get("pooled") or {}
    pa, pk = pooled.get("all_setups") or {}, pooled.get("kronos_filtered") or {}
    for interval, horizons, mode, _, _ in CONFIGS:
        for h in horizons:
            rows = [r for r in results["forecast_metrics"]
                    if r["interval_min"] == interval and r["horizon_steps"] == h]
            pos = sum(1 for r in rows if r["skill_ci95"][0] > 0)
            skill_ok = pos * 2 > len(rows)
            if mode == "investing":
                use, reason = False, (f"investing horizon: observational only "
                                      f"({pos}/{len(rows)} assets with skill CI lower bound > 0)")
            elif not skill_ok:
                use, reason = False, (f"observational: skill CI lower bound > 0 for only "
                                      f"{pos}/{len(rows)} assets")
            elif interval == 60 and h == STRAT_H:
                beats = bool(
                    pk.get("enough_data") and pk.get("trades", 0) > 0
                    and pk["total_net"] > pa.get("total_net", -math.inf)
                    and pk["mean_net"] > pa.get("mean_net", -math.inf)
                )
                use = beats
                reason = ("skill and after-cost strategy improvement both shown" if beats else
                          "observational: skill shown but the Kronos-filtered strategy did not beat "
                          "all setups after costs with enough trades")
            else:
                use, reason = False, ("observational: skill shown but no after-cost strategy test "
                                      "exists for this horizon")
            entries.append({"interval_min": interval, "horizon_steps": h, "mode": mode,
                            "use_in_decisions": use, "reason": reason})
    m = results["model"]
    return {
        "generated_at": results["generated_at"],
        "generated_at_utc": results["generated_at_utc"],
        "model": {k: m[k] for k in ("model_id", "model_revision", "tokenizer_id",
                                    "tokenizer_revision", "code_revision")},
        "entries": entries,
    }


def _f(x: Any, fmt: str) -> str:
    try:
        return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else format(x, fmt)
    except (TypeError, ValueError):
        return str(x)


def render_markdown(r: dict[str, Any]) -> str:
    m = r["model"]
    L = [
        "# Kronos evaluation",
        "",
        f"Generated {r['generated_at_utc']} by `scripts/kronos_eval.py --model {m['name']}` "
        f"in {r['runtime']['seconds']:.0f} s on {r['runtime']['gpu'] or r['runtime']['device']} "
        f"({r['runtime']['precision']}, torch {r['runtime']['torch']}).",
        "",
        f"Model `{m['model_id']}@{m['model_revision']}`, tokenizer "
        f"`{m['tokenizer_id']}@{m['tokenizer_revision']}`, code `{m['code_revision']}`.",
        "All numbers below come from that run (`data/kronos_eval/results.json`). Paper research only.",
        "",
        "## Method",
        "",
        "- Walk-forward, chronological, zero-shot: at origin i the model sees only the last C closed "
        "bars ending at i; the target is close[i+h]. Nothing is fitted on this data.",
        f"- {r['settings']['samples']} independent sampled paths per origin (T={r['settings']['T']}, "
        f"top_p={r['settings']['top_p']}). Point forecast = mean sampled close at h; band = 10th-90th "
        "percentile of the samples (not a confidence interval).",
        "- Baseline: last close (zero return). Errors are on log returns.",
        "- Skill = 1 - MAE_kronos / MAE_baseline; 95% CI from a paired moving-block bootstrap "
        "(blocks cover the overlap of consecutive targets).",
        f"- Hit rate: sign agreement, excluding zero moves; also shown excluding |move| < "
        f"{r['settings']['hit_rate_min_move_logret'] * 1e4:.0f} bps. 95% Wilson CI.",
        "- Overlapping targets (stride < h) make origins strongly dependent: the effective sample "
        "size is far smaller than n, especially for long horizons.",
        "",
        "## Data",
        "",
        "| series | source | bars used | first open (UTC) | last open (UTC) | gap bars dropped |",
        "|---|---|---|---|---|---|",
    ]
    for k, d in r["data"].items():
        L.append(f"| {k} | {d['source']} | {d['rows_used']} | {d['first_open_utc']} | "
                 f"{d['last_open_utc']} | {d['gaps_dropped']} |")
    L += [
        "",
        "## Forecast accuracy",
        "",
        "| asset | interval | h | mode | n | stride | MAE Kronos | MAE baseline | skill | skill 95% CI | "
        "hit rate (CI) | hit excl. small (n) | p10-p90 coverage |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for x in r["forecast_metrics"]:
        L.append(
            f"| {x['asset']} | {x['interval_min']}m | {x['horizon_steps']} | {x['mode']} | {x['n']} | "
            f"{x['stride']} | {_f(x['mae_kronos'], '.5f')} | {_f(x['mae_baseline'], '.5f')} | "
            f"{_f(x['skill'], '+.3f')} | [{_f(x['skill_ci95'][0], '+.3f')}, "
            f"{_f(x['skill_ci95'][1], '+.3f')}] | {_f(x['hit_rate'], '.3f')} "
            f"[{_f(x['hit_ci95'][0], '.2f')}, {_f(x['hit_ci95'][1], '.2f')}] | "
            f"{_f(x['hit_rate_excl_small'], '.3f')} ({x['hit_n_excl_small']}) | "
            f"{_f(x['band_coverage_p10_p90'], '.2f')} |"
        )
    s = r.get("strategy") or {}
    if s:
        L += ["", "## Paper strategy after costs (1h)", "", s["rules"], "",
              "| asset | variant | setups | trades | win rate | mean net/trade | total net | "
              "compounded | max drawdown | note |", "|---|---|---|---|---|---|---|---|---|---|"]
        rows = [(a, d) for a, d in s["assets"].items()] + [("pooled", s["pooled"])]
        for a, d in rows:
            for var in ("all_setups", "kronos_filtered"):
                t = d[var]
                n_set = d.get("setups" if var == "all_setups" else "setups_passing_kronos_filter", "")
                L.append(
                    f"| {a} | {var} | {n_set} | {t['trades']} | {_f(t['win_rate'], '.3f')} | "
                    f"{_f(t['mean_net'], '+.4f')} | {_f(t['total_net'], '+.4f')} | "
                    f"{_f(t['compounded'], '+.4f')} | {_f(t['max_drawdown'], '.4f')} | {t['note']} |"
                )
    L += ["", "## Policy (`data/kronos_eval/policy.json`)", "",
          "| interval | h | mode | use_in_decisions | reason |", "|---|---|---|---|---|"]
    for e in r["policy"]["entries"]:
        L.append(f"| {e['interval_min']}m | {e['horizon_steps']} | {e['mode']} | "
                 f"{str(e['use_in_decisions']).lower()} | {e['reason']} |")
    L += ["", "## Findings", "", "<!-- findings -->", ""]
    return "\n".join(L)


if __name__ == "__main__":
    main()

"""Backtest, walk-forward tuning, sensitivity sweeps and the learning step, for rules on aligned daily candles.

All of them keep the most recent HOLDOUT_FRAC of the bars back: settings are only ever chosen on earlier
bars, and the hold-out is run once at the end and reported on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from trading_ai.lab.data import LabError
from trading_ai.lab.overfit import ROBUST, deflated_sharpe, pbo_cscv, verdict
from trading_ai.lab.sim import HOLDOUT_FRAC, Setup, curve, holdout_start, run, stitch, summary
from trading_ai.lab.stats import finite, simple_returns
from trading_ai.lab.strategies import SIZING_PARAMS, Hold, grid_settings, pinned
from trading_ai.strategies.base import Candles, ParamSpec, Strategy

MIN_FOLD = 25
MIN_TRADES = 4
SWEEP_FACTORS = (0.5, 0.67, 0.8, 1.0, 1.25, 1.5, 2.0)


def _n(candles: dict[str, Candles]) -> int:
    return len(next(iter(candles.values())))


def _min_trades(setup: Setup) -> int:
    return max(MIN_TRADES, 2 * len(setup.symbols))


def _span(candles: dict[str, Candles], a: int, b: int) -> dict[str, Any]:
    ts = next(iter(candles.values())).ts
    b = min(b, len(ts))
    return {"from": float(ts[max(0, a)]), "to": float(ts[b - 1]), "bars": int(b - a)}


def backtest(strategy: Strategy, candles: dict[str, Candles], setup: Setup,
             holdout_frac: float = HOLDOUT_FRAC) -> dict[str, Any]:
    """One fixed setting: the earlier part of the history and the hold-out, each against holding."""
    n = _n(candles)
    warm = strategy.warmup_bars
    hs = holdout_start(n, holdout_frac)
    if hs - warm < 2 * MIN_FOLD:
        raise LabError(f"{n} daily bars leave {max(0, hs - warm)} after the {warm}-bar warm-up and the hold-out; "
                       f"need {2 * MIN_FOLD}. Use shorter averages or symbols with longer history.")
    hold = Hold()
    early, late = run(strategy, candles, setup, warm, hs), run(strategy, candles, setup, hs - 1)
    h_early, h_late = run(hold, candles, setup, warm, hs), run(hold, candles, setup, hs - 1)
    full, h_full = run(strategy, candles, setup, warm), run(hold, candles, setup, warm)
    luck = deflated_sharpe(simple_returns(early.equity), None, setup.bars_per_year)
    v = verdict(is_sharpe=early.metrics["sharpe"], oos_sharpe=late.metrics["sharpe"],
                hold_is_sharpe=h_early.metrics["sharpe"], hold_oos_sharpe=h_late.metrics["sharpe"],
                oos_trades=late.metrics["n_trades"], min_trades=max(2, len(setup.symbols)),
                oos_bars=len(late.equity), min_bars=20, dsr=luck["psr"],
                bars_needed=luck["bars_needed"], bars_have=luck["bars"])
    v["note"] = ("One fixed setting was tested, so the earlier/later comparison checks for luck, not for tuning. "
                 "Use walk-forward to choose settings without fitting to the past.")
    return {
        "tool": "backtest", "strategy": strategy.name, "params": strategy.params, "symbols": list(setup.symbols),
        "sizing": setup.sizing, "bars": n, "warmup": warm,
        "periods": {"earlier": _span(candles, warm, hs), "holdout": _span(candles, hs - 1, n)},
        "earlier": summary(early), "holdout": summary(late),
        "hold_earlier": summary(h_early), "hold_holdout": summary(h_late),
        "full": summary(full), "hold_full": summary(h_full), "luck": luck,
        "curve": curve(full), "hold_curve": curve(h_full),
        "verdict": v,
    }


@dataclass
class _WF:
    result: dict[str, Any]
    best_returns: np.ndarray  # pre-hold-out returns of the setting that was best over that whole span
    trial_returns: np.ndarray  # per-bar returns of every setting tried over that span (T x N)
    inputs: dict[str, Any]  # what the verdict was built from, so it can be re-judged with more trials


def walk_forward(cls: type[Strategy], candles: dict[str, Candles], setup: Setup, *,
                 grid: dict[str, list[float]] | None = None, folds: int = 4, anchored: bool = True,
                 holdout_frac: float = HOLDOUT_FRAC) -> dict[str, Any]:
    """Re-tune on each training window, trade the next window untouched, and stitch the untouched windows."""
    return _walk_forward(cls, candles, setup, grid=grid, folds=folds, anchored=anchored,
                         holdout_frac=holdout_frac).result


def _walk_forward(cls: type[Strategy], candles: dict[str, Candles], setup: Setup, *,
                  grid: dict[str, list[float]] | None, folds: int, anchored: bool, holdout_frac: float) -> _WF:
    n = _n(candles)
    hs = holdout_start(n, holdout_frac)
    max_warm = hs - (folds + 1) * MIN_FOLD
    settings = grid_settings(cls, grid)
    strategies = [s for s in (cls(p) for p in settings) if s.warmup_bars <= max_warm]
    dropped = len(settings) - len(strategies)
    if not strategies:
        raise LabError(f"{n} daily bars leave room for at most {max(0, max_warm)} warm-up bars with {folds} folds "
                       f"of {MIN_FOLD} bars and the hold-out; every setting in the grid needs more. Use fewer "
                       "folds, shorter settings or symbols with longer history.")
    warm = max(s.warmup_bars for s in strategies)
    seg = (hs - warm) // (folds + 1)
    hold = Hold()
    rows: list[dict[str, Any]] = []
    tests, hold_tests, is_sharpes, picks = [], [], [], []
    for k in range(folds):
        train_a = warm if anchored else warm + k * seg
        train_b = warm + (k + 1) * seg
        test_b = warm + (k + 2) * seg if k < folds - 1 else hs
        scored = []
        for s in strategies:
            m = run(s, candles, setup, train_a, train_b).metrics
            # a setting that barely trades has a meaningless Sharpe: it ranks after every setting that does
            scored.append((m["n_trades"] >= 2, float(m["sharpe"]), s))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        _, is_sr, best = scored[0]
        test = run(best, candles, setup, train_b - 1, test_b)
        h = run(hold, candles, setup, train_b - 1, test_b)
        tests.append(test)
        hold_tests.append(h)
        is_sharpes.append(is_sr)
        picks.append(best.params)
        rows.append({"fold": k + 1, "train": _span(candles, train_a, train_b),
                     "test_period": _span(candles, train_b - 1, test_b), "params": best.params,
                     "train_sharpe": finite(is_sr, 3), "test": summary(test), "hold_test": summary(h)})

    stitched, oos_r = stitch(tests, setup.bars_per_year)
    hold_stitched, _ = stitch(hold_tests, setup.bars_per_year)
    # every setting over the whole span before the hold-out: the luck and overfitting checks
    full_runs = [run(s, candles, setup, warm, hs) for s in strategies]
    mat = np.column_stack([simple_returns(r.equity) for r in full_runs])
    best_i = int(np.argmax([r.metrics["sharpe"] for r in full_runs]))
    final = strategies[best_i]
    dsr = deflated_sharpe(mat[:, best_i], mat, setup.bars_per_year)
    pbo = pbo_cscv(mat)
    hold_full = run(hold, candles, setup, warm, hs)
    late, h_late = run(final, candles, setup, hs - 1), run(hold, candles, setup, hs - 1)

    is_mean = float(np.mean(is_sharpes))
    oos_sharpe = float(stitched.metrics["sharpe"])
    changes = sum(1 for a, b in zip(picks, picks[1:], strict=False) if a != b)
    inputs = {"is_sharpe": is_mean, "oos_sharpe": oos_sharpe,
              "hold_is_sharpe": float(hold_full.metrics["sharpe"]),
              "hold_oos_sharpe": float(hold_stitched.metrics["sharpe"]),
              "oos_trades": int(stitched.n_trades), "min_trades": _min_trades(setup), "oos_bars": len(oos_r),
              "pbo": pbo["pbo"] if pbo else None, "pbo_loss": pbo["oos_loss_rate"] if pbo else None}
    v = _judge(inputs, dsr, folds, changes)
    result = {
        "tool": "walk_forward", "strategy": cls.name, "symbols": list(setup.symbols), "sizing": setup.sizing,
        "bars": n, "warmup": warm, "settings_tried": len(strategies), "settings_dropped": dropped,
        "folds": rows, "anchored": anchored,
        "out_of_sample": summary(stitched), "hold_out_of_sample": summary(hold_stitched),
        "efficiency": finite(oos_sharpe / is_mean, 3) if is_mean > 0 else None,
        "settings_changes": changes, "deflated_sharpe": dsr, "pbo": pbo,
        "final_params": final.params, "holdout": summary(late), "hold_holdout": summary(h_late),
        "holdout_period": _span(candles, hs - 1, n),
        "curve": curve(stitched), "hold_curve": curve(hold_stitched),
        "verdict": v,
    }
    if dropped:
        result["note"] = (f"{dropped} setting(s) in the grid needed more warm-up than this history allows "
                          "and were left out.")
    return _WF(result, mat[:, best_i], mat, inputs)


def _judge(inputs: dict[str, Any], dsr: dict[str, Any], folds: int, changes: int) -> dict[str, Any]:
    # No "all settings work equally well" excuse for a high PBO here: on a drifting price every long-biased
    # setting makes money, so "the pick rarely lost" is what market drift looks like, not an edge. On 200 noise
    # seeds that excuse caused 7 of the 8 false "robust" labels for these tools (docs/LAB_GATE_EVAL.md). The
    # number is still reported; only the market-neutral pairs and stat-arb tools use it in the verdict.
    v = verdict(**(inputs | {"pbo_loss": None}), dsr=dsr["dsr"], bars_needed=dsr["bars_needed"],
                bars_have=dsr["bars"])
    if changes == folds - 1 and folds > 2:
        v["reasons"].append("the chosen settings changed at every re-tune: the best setting is unstable")
    return v


def _sweep_values(spec: ParamSpec, base: float) -> list[float]:
    """Values around the base setting: half to double it, inside the allowed range."""
    if spec.kind == "int" and spec.high - spec.low <= 1:
        raw: list[float] = [spec.low, spec.high]
    elif base == 0:
        raw = [float(x) for x in np.linspace(spec.low, spec.high, 5)]
    else:
        raw = [base * f for f in SWEEP_FACTORS]
    out = {int(round(min(max(v, spec.low), spec.high))) if spec.kind == "int"
           else round(float(min(max(v, spec.low), spec.high)), 4) for v in raw}
    return sorted(out | {base})


def sensitivity(cls: type[Strategy], params: dict[str, Any] | None, candles: dict[str, Candles], setup: Setup, *,
                pair: tuple[str, str] | None = None, holdout_frac: float = HOLDOUT_FRAC) -> dict[str, Any]:
    """How much the result moves when each setting, the costs, or two settings together are changed."""
    try:
        base_p = cls.validate_params(pinned(cls, params))
    except ValueError as e:
        raise LabError(str(e)) from None
    base = cls(base_p)
    n = _n(candles)
    hs = holdout_start(n, holdout_frac)
    max_warm = hs - 2 * MIN_FOLD
    if base.warmup_bars > max_warm:
        raise LabError(f"these settings need {base.warmup_bars} warm-up bars, leaving {max(0, hs - base.warmup_bars)} "
                       f"before the hold-out; need {2 * MIN_FOLD}. Use shorter settings or longer history.")
    specs = {p.name: p for p in cls.param_specs if p.name not in SIZING_PARAMS}
    sweeps = {name: _sweep_values(spec, base_p[name]) for name, spec in specs.items()}

    def fits(p: dict[str, Any]) -> dict[str, Any] | None:
        try:
            ok = cls.validate_params(p)
        except ValueError:
            return None
        return ok if cls(ok).warmup_bars <= max_warm else None

    variants = [(name, v, p) for name, vals in sweeps.items() for v in vals
                if (p := fits(dict(base_p, **{name: v}))) is not None]
    dropped = sum(len(v) for v in sweeps.values()) - len(variants)
    warm = max([cls(p).warmup_bars for _, _, p in variants] + [base.warmup_bars])
    base_res = run(base, candles, setup, warm, hs)
    base_sr = float(base_res.metrics["sharpe"])
    rows = [{"param": name, "value": v, "is_base": v == base_p[name], **summary(run(cls(p), candles, setup, warm, hs))}
            for name, v, p in variants]
    costs = [{"multiple": m, "cost_bps": round(setup.cost_bps * m, 2),
              **summary(run(base, candles, setup.with_cost(m), warm, hs))} for m in (0.0, 0.5, 1.0, 2.0, 3.0)]
    heat = None
    if pair:
        a, b = pair
        if a not in specs or b not in specs or a == b:
            raise LabError(f"pick two different settings of {cls.name}: {', '.join(specs)}")
        cells: list[float | None] = []
        for x in sweeps[a]:
            for y in sweeps[b]:
                p = fits(dict(base_p, **{a: x, b: y}))
                cells.append(None if p is None or cls(p).warmup_bars > warm
                             else finite(run(cls(p), candles, setup, warm, hs).metrics["sharpe"], 3))
        heat = {"x": a, "y": b, "x_values": sweeps[a], "y_values": sweeps[b], "sharpe": cells}

    near = _neighbours(rows, sweeps, base_p)
    nb_sr = [r["sharpe"] for r in near if r["sharpe"] is not None]
    all_sr = [r["sharpe"] for r in rows if r["sharpe"] is not None and not r["is_base"]]
    share_pos = sum(1 for x in all_sr if x > 0) / len(all_sr) if all_sr else 0.0
    reasons: list[str] = []
    label = "stable"
    if base_sr <= 0:
        label = "no edge"
        reasons.append(f"Sharpe {base_sr:.2f} at these settings before any change")
    else:
        if nb_sr and float(np.median(nb_sr)) < 0.5 * base_sr:
            label = "fragile"
            reasons.append(f"nearby settings have a median Sharpe of {float(np.median(nb_sr)):.2f} against "
                           f"{base_sr:.2f} here: a lone peak, the classic sign of a setting fitted to noise")
        cost2 = next(c for c in costs if c["multiple"] == 2.0)
        if (cost2["sharpe"] or 0.0) <= 0:
            label = "fragile"
            reasons.append("doubling the trading costs wipes out the edge")
        if label == "stable":
            reasons.append(f"{share_pos:.0%} of the tested variations kept a positive Sharpe")
    late = run(base, candles, setup, hs - 1)
    out = {
        "tool": "sensitivity", "strategy": cls.name, "params": base_p, "symbols": list(setup.symbols),
        "sizing": setup.sizing, "period": _span(candles, warm, hs), "base": summary(base_res), "sweeps": rows,
        "costs": costs, "heatmap": heat, "share_positive": finite(share_pos, 3),
        "holdout": summary(late), "holdout_period": _span(candles, hs - 1, n),
        "verdict": {"label": label, "reasons": reasons,
                    "text": {"stable": "Small changes to the settings or costs do not change the picture.",
                             "fragile": "The result depends on exact settings or low costs: likely overfit.",
                             "no edge": "There is no edge at these settings to be sensitive about."}[label]},
    }
    if dropped:
        out["note"] = f"{dropped} variation(s) needed more warm-up than this history allows and were left out."
    return out


def _neighbours(rows: list[dict[str, Any]], sweeps: dict[str, list[float]], base: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for name, vals in sweeps.items():
        i = vals.index(base[name])
        near = {vals[j] for j in (i - 1, i + 1) if 0 <= j < len(vals)}
        out += [r for r in rows if r["param"] == name and r["value"] in near]
    return out


def learn(candles: dict[str, Candles], setup: Setup, strategies: list[type[Strategy]], *,
          folds: int = 3, holdout_frac: float = HOLDOUT_FRAC) -> dict[str, Any]:
    """The learning step: walk-forward every rule family, judge each against every setting tried across all
    families (so trying more rules raises the bar), and keep the most robust one only if it also held up on
    the hold-out. Holding is the default when nothing passes."""
    runs: list[tuple[type[Strategy], _WF]] = []
    results: list[dict[str, Any]] = []
    for cls in strategies:
        try:
            runs.append((cls, _walk_forward(cls, candles, setup, grid=None, folds=folds, anchored=True,
                                            holdout_frac=holdout_frac)))
        except LabError as e:
            results.append({"strategy": cls.name, "status": "not tested", "why": str(e)})
    # every setting of every family counts against each winner; the families' spans all end where the
    # hold-out starts, so their common tail lines up day by day
    tail = min((wf.trial_returns.shape[0] for _, wf in runs), default=0)
    all_trials = np.hstack([wf.trial_returns[-tail:] for _, wf in runs]) if runs and tail else None
    for cls, wf in runs:
        r = wf.result
        dsr = deflated_sharpe(wf.best_returns, all_trials, setup.bars_per_year)
        v = _judge(wf.inputs, dsr, folds, r["settings_changes"])
        ho, hh = r["holdout"], r["hold_holdout"]
        status, why = "rejected", v["text"]
        if v["label"] == ROBUST:
            if (ho["sharpe"] or 0.0) <= 0 and (ho["sharpe"] or 0.0) < (hh["sharpe"] or 0.0):
                why = (f"passed the tuning checks but lost money on the hold-out (Sharpe {ho['sharpe']}) while "
                       f"holding did better ({hh['sharpe']})")
            else:
                status, why = "passed", "passed every overfitting and underfitting check and held up on the hold-out"
        results.append({"strategy": cls.name, "status": status, "why": why, "verdict": v,
                        "final_params": r["final_params"], "out_of_sample": r["out_of_sample"],
                        "hold_out_of_sample": r["hold_out_of_sample"], "holdout": ho, "hold_holdout": hh,
                        "deflated_sharpe": dsr, "pbo": r["pbo"], "efficiency": r["efficiency"],
                        "settings_tried": r["settings_tried"], "curve": r["curve"], "hold_curve": r["hold_curve"]})
    passed = sorted((x for x in results if x["status"] == "passed"),
                    key=lambda x: x["out_of_sample"]["sharpe"] or 0.0, reverse=True)
    pick = passed[0] if passed else None
    return {
        "tool": "learn", "symbols": list(setup.symbols), "sizing": setup.sizing, "results": results,
        "total_settings_tried": int(all_trials.shape[1]) if all_trials is not None else 0,
        "pick": pick["strategy"] if pick else None, "pick_params": pick["final_params"] if pick else None,
        "summary": (f"{pick['strategy']} passed every overfitting and underfitting check and the hold-out."
                    if pick else "No rule passed the overfitting and underfitting checks on this data, so none "
                                 "is recommended. Simply holding stays the baseline."),
    }

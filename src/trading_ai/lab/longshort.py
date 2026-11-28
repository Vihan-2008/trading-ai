"""Long-short research: pairs trading and cross-sectional statistical arbitrage, on aligned daily closes.

Both hold some symbols short, so they are simulated on returns with signed weights rather than with the
long-only backtester:

* Pairs: in each training window, find pairs whose price spread (log A - beta * log B) was mean-reverting
  (Engle-Granger: the regression residual passes an ADF test, with a usable half-life). Hedge ratio, spread
  mean and spread spread are frozen from that window. In the next window, go long the spread when it is far
  below its mean and short it when far above, and close it when it comes back (or at a stop).
* Statistical arbitrage: every few days, rank the symbols by their return over the last few days relative to
  the group, and hold the laggards long and the leaders short in equal money (short-term reversal).

The same protections as the rest of the lab apply: settings are chosen on earlier data only, each window is
then traded untouched, the most recent 20% is kept back and run once, and the luck and overfitting checks
(deflated Sharpe, PBO) are run on every setting that was tried. The benchmark is cash, not holding: a
market-neutral book has to earn its keep on its own.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from trading_ai.lab.data import LabError
from trading_ai.lab.overfit import deflated_sharpe, pbo_cscv, verdict
from trading_ai.lab.sim import HOLDOUT_FRAC, START_CASH, holdout_start
from trading_ai.lab.stats import adf_t, finite, half_life, max_drawdown, ols, sharpe

Kind = Literal["pairs", "stat_arb"]
ENGLE_GRANGER_5PCT = -3.34  # residual-ADF critical value for two series with a constant (about 5%)
STOP_Z = 4.0  # a spread this far out is treated as a broken relationship: close and wait
MAX_PAIRS = 5
MIN_FOLD = 30
MIN_TRADES = 4
# Yearly cost of borrowing what is held short, in basis points of the short amount: the same rates the trade
# replay (scripts/replay_eval.py) and the proposed `short:` blocks of config/market_limits.yaml use, so the Lab
# and the replay judge shorts on the same costs. Indian cash shares cannot be held short overnight.
BORROW_BPS_YEAR = {"crypto": 4400.0, "us": 300.0}
PAIR_GRID: list[dict[str, float]] = [{"entry_z": e, "exit_z": x} for e in (1.5, 2.0, 2.5) for x in (0.0, 0.5)]
STAT_GRID: list[dict[str, float]] = [{"lookback": float(lb), "hold": float(h)} for lb in (1, 2, 3, 5, 10, 20) for h in (1, 5)]
COST_MULTIPLES = (0.0, 1.0, 2.0, 3.0)


@dataclass(frozen=True)
class LSSetup:
    market: str
    symbols: tuple[str, ...]
    bars_per_year: float
    cost_bps: float  # per buy or sell, in bps of the amount traded
    borrow_bps_year: float

    @property
    def sizing(self) -> str:
        return (f"Equal money long and short (market-neutral), the whole account working in total; costs "
                f"{self.cost_bps:.1f} bps per buy or sell plus {self.borrow_bps_year:.0f} bps a year to borrow "
                "what is held short. Weights are reset to target every day.")


@dataclass
class Run:
    """Per-bar parts of a run, kept apart so costs can be changed afterwards."""

    ts: np.ndarray  # timestamps of the bars the returns belong to
    gross: np.ndarray  # return before costs
    turnover: np.ndarray  # sum of |weight change| traded at the close before the bar
    short: np.ndarray  # money held short over the bar (fraction of the account)
    long: np.ndarray
    entries: int  # new positions opened

    def net(self, cost_bps: float, borrow_bps_year: float, bars_per_year: float) -> np.ndarray:
        return self.gross - self.turnover * cost_bps / 1e4 - self.short * borrow_bps_year / 1e4 / bars_per_year


def setup_for(market: str, symbols: tuple[str, ...], bars_per_year: float, cost: float) -> LSSetup:
    if market not in BORROW_BPS_YEAR:
        raise LabError("Indian cash-market shares cannot be held short overnight, so a long-short test on daily "
                       "prices would not be tradable there. Try crypto or US symbols.")
    return LSSetup(market, symbols, bars_per_year, cost, BORROW_BPS_YEAR[market])


# ------------------------------------------------------------------------------------------- simulation
def _run(w: np.ndarray, rets: np.ndarray, ts: np.ndarray, a: int, b: int) -> Run:
    """w[t] (rows a..b-1) is decided at the close of bar t and held over bar t+1. Starts and ends flat at a."""
    ww = w[a:b]
    prev = np.vstack([np.zeros((1, ww.shape[1])), ww[:-1]])
    turnover = np.abs(ww - prev).sum(axis=1)
    held = ww[:-1]
    entries = int(np.sum((prev == 0) & (ww != 0)))
    trade = turnover[:-1].copy()
    if len(trade):
        trade[-1] += float(np.abs(held[-1]).sum())  # close everything at the end of the window
    return Run(ts[a + 1:b], np.sum(held * rets[a + 1:b], axis=1), trade,
               np.sum(np.maximum(-held, 0.0), axis=1), np.sum(np.maximum(held, 0.0), axis=1), entries)


def _join(runs: list[Run]) -> Run:
    if not runs:
        z = np.zeros(0)
        return Run(z, z, z, z, z, 0)
    def cat(f: str) -> np.ndarray:
        return np.concatenate([getattr(r, f) for r in runs])

    return Run(cat("ts"), cat("gross"), cat("turnover"), cat("short"), cat("long"), sum(r.entries for r in runs))


@dataclass(frozen=True)
class Pair:
    a: int
    b: int
    alpha: float
    beta: float
    mu: float
    sd: float
    adf: float
    half_life: float


def select_pairs(logp: np.ndarray, a: int, b: int, limit: int = MAX_PAIRS) -> tuple[list[Pair], int]:
    """Pairs that were mean-reverting over bars a..b-1, most strongly first. Also returns how many were tested."""
    found: list[Pair] = []
    tested = 0
    for i, j in itertools.combinations(range(logp.shape[1]), 2):
        tested += 1
        alpha, beta, resid = ols(logp[a:b, i], logp[a:b, j])
        if beta <= 0:
            continue  # a pair that moves in opposite directions is not a spread
        t = adf_t(resid, 1)
        hl = half_life(resid)
        sd = float(np.std(resid, ddof=1))
        if math.isfinite(t) and t < ENGLE_GRANGER_5PCT and hl is not None and 1.0 <= hl <= (b - a) / 4 and sd > 0:
            found.append(Pair(i, j, alpha, beta, float(np.mean(resid)), sd, t, hl))
    found.sort(key=lambda p: p.adf)
    chosen: list[Pair] = []
    used: set[int] = set()
    for p in found:  # one symbol in at most one pair, so the book is not one big bet on it
        if p.a in used or p.b in used:
            continue
        chosen.append(p)
        used |= {p.a, p.b}
        if len(chosen) >= limit:
            break
    return chosen, tested


def pair_positions(logp: np.ndarray, p: Pair, a: int, b: int, entry_z: float,
                   exit_z: float) -> tuple[np.ndarray, np.ndarray]:
    """The rule for one pair over bars a..b-1: its position (+1 holds the spread bought: a long, b short; -1 the
    other way round; 0 flat) and its z-score at each bar. Shared by the Lab, the gate and live paper trading."""
    z = (logp[a:b, p.a] - p.alpha - p.beta * logp[a:b, p.b] - p.mu) / p.sd
    out = np.zeros(len(z), dtype=int)
    pos, locked = 0, False
    for k, zt in enumerate(z):
        if locked and abs(zt) < entry_z:
            locked = False
        if pos != 0 and (abs(zt) > STOP_Z or (pos == 1 and zt >= -exit_z) or (pos == -1 and zt <= exit_z)):
            locked = abs(zt) > STOP_Z
            pos = 0
        if pos == 0 and not locked and abs(zt) <= STOP_Z:
            pos = -1 if zt > entry_z else (1 if zt < -entry_z else 0)
        out[k] = pos
    return out, z


def pair_weights(logp: np.ndarray, pairs: list[Pair], a: int, b: int, entry_z: float, exit_z: float) -> np.ndarray:
    w = np.zeros_like(logp)
    if not pairs:
        return w
    g = 1.0 / len(pairs)
    for p in pairs:
        pos, _ = pair_positions(logp, p, a, b, entry_z, exit_z)
        for k, ps in enumerate(pos):
            if ps:
                w[a + k, p.a] += ps * g / (1 + p.beta)
                w[a + k, p.b] -= ps * g * p.beta / (1 + p.beta)
    return w


def freeze_pairs(pairs: list[Pair], symbols: tuple[str, ...]) -> list[dict[str, Any]]:
    """Pairs as stored on a confirmed finding: by symbol, so later changes to the aligned history do not matter."""
    return [{"a": symbols[p.a], "b": symbols[p.b], "alpha": float(p.alpha), "beta": float(p.beta), "mu": float(p.mu),
             "sd": float(p.sd), "half_life": float(p.half_life)} for p in pairs]


def thaw_pair(d: dict[str, Any], symbols: tuple[str, ...]) -> Pair | None:
    """A stored pair back on the columns of `symbols` (None if a symbol is missing)."""
    if d.get("a") not in symbols or d.get("b") not in symbols:
        return None
    return Pair(symbols.index(d["a"]), symbols.index(d["b"]), float(d["alpha"]), float(d["beta"]), float(d["mu"]),
                float(d["sd"]), 0.0, float(d.get("half_life") or 0.0))


def stat_arb_weights(rets: np.ndarray, a: int, b: int, lookback: int, hold: int) -> np.ndarray:
    """Every `hold` bars: weight each symbol against its return over `lookback` bars relative to the group's
    average, scaled so long and short are each half the account."""
    n, m = rets.shape
    w = np.zeros((n, m))
    cur = np.zeros(m)
    for t in range(a, b):
        if (t - a) % hold == 0 and t - lookback + 1 >= 1:
            s = rets[t - lookback + 1:t + 1].sum(axis=0)
            d = -(s - s.mean())
            tot = np.abs(d).sum()
            cur = d / tot if tot > 1e-12 else np.zeros(m)
        w[t] = cur
    return w


# ------------------------------------------------------------------------------------------- reporting
def _summary(r: Run, s: LSSetup, cost_mult: float = 1.0) -> dict[str, Any]:
    net = r.net(s.cost_bps * cost_mult, s.borrow_bps_year, s.bars_per_year)
    eq = np.concatenate([[1.0], np.cumprod(1.0 + net)])
    costs = float(np.sum(r.turnover) * s.cost_bps * cost_mult / 1e4)
    borrow = float(np.sum(r.short) * s.borrow_bps_year / 1e4 / s.bars_per_year)
    return {
        "return": finite(eq[-1] - 1.0, 4),
        "sharpe": finite(sharpe(net, s.bars_per_year), 3) if len(net) > 2 else None,
        "max_drawdown": finite(max_drawdown(eq), 4),
        "volatility": finite(float(np.std(net, ddof=1) * math.sqrt(s.bars_per_year)), 4) if len(net) > 2 else None,
        "trades": r.entries,
        "costs": finite(costs, 4), "borrow": finite(borrow, 4),
        "time_invested": finite(float(np.mean((r.long + r.short) > 0)), 3) if len(net) else None,
        "avg_short": finite(float(np.mean(r.short)), 3) if len(net) else None,
        "bars": len(net),
    }


def _curve(r: Run, s: LSSetup, points: int = 160) -> list[list[float]]:
    net = r.net(s.cost_bps, s.borrow_bps_year, s.bars_per_year)
    eq = START_CASH * np.concatenate([[1.0], np.cumprod(1.0 + net)])
    ts = np.concatenate([[r.ts[0] - (r.ts[1] - r.ts[0]) if len(r.ts) > 1 else 0.0], r.ts]) if len(r.ts) else np.zeros(1)
    idx = np.unique(np.linspace(0, len(eq) - 1, min(points, len(eq))).astype(int))
    return [[float(ts[i]), round(float(eq[i]), 2)] for i in idx]


def _sr(r: Run, s: LSSetup) -> float:
    net = r.net(s.cost_bps, s.borrow_bps_year, s.bars_per_year)
    return float(sharpe(net, s.bars_per_year)) if len(net) > 2 else 0.0


def _span(ts: np.ndarray, a: int, b: int) -> dict[str, Any]:
    b = min(b, len(ts))
    return {"from": float(ts[max(0, a)]), "to": float(ts[b - 1]), "bars": int(b - a)}


# ------------------------------------------------------------------------------------------- walk-forward
def walk_forward(kind: Kind, closes: np.ndarray, ts: np.ndarray, s: LSSetup, *, folds: int = 4,
                 anchored: bool = True, holdout_frac: float = HOLDOUT_FRAC) -> dict[str, Any]:
    """closes: T x N aligned daily closes in the order of s.symbols."""
    px = np.asarray(closes, dtype=float)
    if px.ndim != 2 or px.shape[1] < (2 if kind == "pairs" else 4):
        raise LabError("pairs trading needs at least 2 symbols" if kind == "pairs"
                       else "statistical arbitrage ranks symbols against each other: give at least 4")
    if np.any(~np.isfinite(px)) or np.any(px <= 0):
        raise LabError("some closes are missing or not positive")
    n = len(px)
    logp = np.log(px)
    rets = np.vstack([np.zeros((1, px.shape[1])), px[1:] / px[:-1] - 1.0])
    grid = PAIR_GRID if kind == "pairs" else STAT_GRID
    warm = 0 if kind == "pairs" else max(int(g["lookback"]) for g in STAT_GRID)
    hs = holdout_start(n, holdout_frac)
    seg = (hs - warm) // (folds + 1)
    if seg < MIN_FOLD:
        raise LabError(f"{n} daily bars give {seg}-bar windows with {folds} folds and the hold-out; need {MIN_FOLD}. "
                       "Use fewer folds or symbols with longer history.")

    def weights(params: dict[str, float], a: int, b: int, pairs: list[Pair]) -> np.ndarray:
        if kind == "pairs":
            return pair_weights(logp, pairs, a, b, params["entry_z"], params["exit_z"])
        return stat_arb_weights(rets, a, b, int(params["lookback"]), int(params["hold"]))

    def label(pairs: list[Pair]) -> list[dict[str, Any]]:
        return [{"long_short": [s.symbols[p.a], s.symbols[p.b]], "hedge_ratio": finite(p.beta, 3),
                 "adf_t": finite(p.adf, 2), "half_life_days": finite(p.half_life, 1)} for p in pairs]

    rows: list[dict[str, Any]] = []
    tests: list[Run] = []
    per_setting: list[list[Run]] = [[] for _ in grid]
    is_srs: list[float] = []
    picks: list[dict[str, float]] = []
    pairs_tested = 0
    for k in range(folds):
        ta = warm if anchored else warm + k * seg
        tb = warm + (k + 1) * seg
        te = warm + (k + 2) * seg if k < folds - 1 else hs
        pairs: list[Pair] = []
        if kind == "pairs":
            pairs, pairs_tested = select_pairs(logp, ta, tb)
        scored = []
        for gi, g in enumerate(grid):
            tr = _run(weights(g, ta, tb, pairs), rets, ts, ta, tb)
            scored.append((tr.entries >= 2, _sr(tr, s), gi))
            per_setting[gi].append(_run(weights(g, tb - 1, te, pairs), rets, ts, tb - 1, te))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        _, is_sr, best = scored[0]
        test = per_setting[best][-1]
        tests.append(test)
        is_srs.append(is_sr)
        picks.append(grid[best])
        row: dict[str, Any] = {"fold": k + 1, "train": _span(ts, ta, tb), "test_period": _span(ts, tb - 1, te),
                               "params": grid[best], "train_sharpe": finite(is_sr, 3), "test": _summary(test, s)}
        if kind == "pairs":
            row["pairs"] = label(pairs)
        rows.append(row)

    oos = _join(tests)
    settings_oos = [_join(rs) for rs in per_setting]
    mat = np.column_stack([r.net(s.cost_bps, s.borrow_bps_year, s.bars_per_year) for r in settings_oos])
    best_i = int(np.argmax([_sr(r, s) for r in settings_oos]))
    dsr = deflated_sharpe(mat[:, best_i], mat, s.bars_per_year)
    pbo = pbo_cscv(mat)

    # the hold-out: fit on everything before it, choose the setting there, then trade it once
    final_pairs: list[Pair] = []
    if kind == "pairs":
        final_pairs, _ = select_pairs(logp, warm, hs)
    fin = max(range(len(grid)), key=lambda gi: _sr(_run(weights(grid[gi], warm, hs, final_pairs), rets, ts, warm, hs), s))
    late = _run(weights(grid[fin], hs - 1, n, final_pairs), rets, ts, hs - 1, n)

    mkt = np.mean(rets, axis=1)  # the symbols held in equal parts, for context only
    def mkt_sr(a: int, b: int) -> float | None:
        return finite(sharpe(mkt[a + 1:b], s.bars_per_year), 3) if b - a > 3 else None

    oos_sr = _sr(oos, s)
    changes = sum(1 for x, y in zip(picks, picks[1:], strict=False) if x != y)
    v = verdict(is_sharpe=float(np.mean(is_srs)), oos_sharpe=oos_sr, hold_is_sharpe=0.0, hold_oos_sharpe=0.0,
                oos_trades=oos.entries, min_trades=MIN_TRADES, oos_bars=len(oos.gross),
                pbo=pbo["pbo"] if pbo else None, pbo_loss=pbo["oos_loss_rate"] if pbo else None, dsr=dsr["dsr"], bars_needed=dsr["bars_needed"],
                bars_have=dsr["bars"])
    if changes == folds - 1 and folds > 2:
        v["reasons"].append("the chosen settings changed at every re-tune: the best setting is unstable")
    if kind == "pairs" and not any(r.get("pairs") for r in rows):
        v["reasons"].append("no pair passed the mean-reversion test in any training window")
    first_test = warm + seg - 1
    out: dict[str, Any] = {
        "tool": "pairs" if kind == "pairs" else "stat_arb", "symbols": list(s.symbols), "sizing": s.sizing,
        "bars": n, "warmup": warm, "settings_tried": len(grid), "folds": rows, "anchored": anchored,
        "out_of_sample": _summary(oos, s), "benchmark": "cash (the book is market-neutral)",
        "market_sharpe_out_of_sample": mkt_sr(first_test, hs),
        "cost_check": [{"cost_multiple": c, **_summary(oos, s, c)} for c in COST_MULTIPLES],
        "efficiency": finite(oos_sr / float(np.mean(is_srs)), 3) if np.mean(is_srs) > 0 else None,
        "settings_changes": changes, "deflated_sharpe": dsr, "pbo": pbo,
        "final_params": grid[fin], "holdout": _summary(late, s), "holdout_period": _span(ts, hs - 1, n),
        "market_sharpe_holdout": mkt_sr(hs - 1, n),
        "curve": _curve(oos, s), "verdict": v, "needs_short_selling": True,
        "short_note": ("Holds symbols short. The paper books can only do this where short selling is switched on "
                       "for the market; otherwise treat the result as research."),
    }
    if kind == "pairs":
        out["pairs_tested"] = pairs_tested
        out["final_pairs"] = label(final_pairs)
        out["pair_note"] = (f"{pairs_tested} pairs were tested in each training window; with many pairs some pass "
                            "the mean-reversion test by chance, which is why only the later, untouched windows count.")
    return out

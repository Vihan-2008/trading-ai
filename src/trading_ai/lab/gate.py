"""The gate between a Strategy Lab finding and paper trading (docs/LAB_GATE_EVAL.md).

A "robust" label is not enough on its own: on pure noise about 1.5% of Lab runs earn it, and a weekly cycle
runs about 15. So a finding has to pass two more steps before it may trade:

1. Candidate: robust, a positive Sharpe on the hold-out, and a deflated Sharpe above a Bonferroni bar for the
   number of families (tool x market x symbol set) tried in the last year, counted as at least 15. The
   settings and the last bar the Lab saw are then frozen.
2. Forward confirmation: the frozen settings are run on bars the Lab never saw. At 60, 90 and 120 new daily
   bars it needs at least 6 trades, a t-statistic of the daily returns of at least 1.28 and (for tools that
   only buy) a return above holding the same symbols. Not confirmed by 120 bars means expired.

Everything here is computation only: no database, no orders. The forward runs reuse the Lab's own
simulators, so a forward result is measured exactly as the Lab measured the finding.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from trading_ai.lab import longshort as ls
from trading_ai.lab.overfit import ROBUST
from trading_ai.lab.sim import Setup, run
from trading_ai.lab.stats import simple_returns
from trading_ai.lab.strategies import Hold
from trading_ai.strategies.base import Candles, Strategy

ALPHA = 0.05
MIN_FAMILIES = 15
CHECKPOINTS = (60, 90, 120)
MIN_TRADES = 6
T_MIN = 1.28  # one-sided, about 10%
LOCKOUT_BARS = 90  # an expired family waits this many new bars before it can be a candidate again

State = Literal["waiting", "confirmed", "expired"]


def candidate_bar(families: int) -> float:
    """The deflated Sharpe a finding needs: 1 - 5% / families tried, with families counted as at least 15."""
    return 1.0 - ALPHA / max(MIN_FAMILIES, int(families))


def candidate(result: dict[str, Any], families: int) -> dict[str, Any]:
    """Whether a Lab walk-forward result may become a candidate. Reasons are in plain words."""
    reasons: list[str] = []
    label = (result.get("verdict") or {}).get("label")
    if label != ROBUST:
        reasons.append(f"the Lab's verdict is {label!r}, not robust")
    hold_sr = (result.get("holdout") or {}).get("sharpe")
    if not (isinstance(hold_sr, (int, float)) and math.isfinite(hold_sr) and hold_sr > 0):
        reasons.append("it did not make money on the most recent 20% that was kept back")
    bar = candidate_bar(families)
    dsr = (result.get("deflated_sharpe") or {}).get("dsr")
    if not (isinstance(dsr, (int, float)) and math.isfinite(dsr) and dsr >= bar):
        shown = f"{dsr:.4f}" if isinstance(dsr, (int, float)) and math.isfinite(dsr) else "unknown"
        reasons.append(f"its deflated Sharpe {shown} is below {bar:.4f}, the bar for {max(MIN_FAMILIES, families)} "
                       "families tried in the last year")
    return {"ok": not reasons, "reasons": reasons, "bar": bar}


def t_stat(r: np.ndarray) -> float:
    r = np.asarray(r, dtype=float)
    if len(r) < 2:
        return 0.0
    sd = float(np.std(r, ddof=1))
    return float(np.mean(r)) / sd * math.sqrt(len(r)) if sd > 1e-12 else 0.0


@dataclass(frozen=True)
class Forward:
    """What the frozen settings did on bars the Lab never saw."""

    returns: np.ndarray  # daily net returns
    trades: int
    hold_return: float | None  # holding the same symbols over the same bars; None for market-neutral tools

    @property
    def bars(self) -> int:
        return len(self.returns)

    @property
    def total_return(self) -> float:
        return float(np.prod(1.0 + self.returns) - 1.0) if len(self.returns) else 0.0


def check(fw: Forward) -> dict[str, Any]:
    """One checkpoint: passes on enough trades, a high enough t-statistic and (when given) beating holding."""
    t = t_stat(fw.returns)
    reasons: list[str] = []
    if fw.trades < MIN_TRADES:
        reasons.append(f"{fw.trades} trades, need {MIN_TRADES}")
    if t < T_MIN:
        reasons.append(f"t-statistic {t:.2f}, need {T_MIN}")
    if fw.hold_return is not None and fw.total_return <= fw.hold_return:
        reasons.append(f"returned {fw.total_return:.2%}, holding returned {fw.hold_return:.2%}")
    return {"pass": not reasons, "t": round(t, 3), "trades": fw.trades, "bars": fw.bars,
            "return": round(fw.total_return, 5), "hold_return": None if fw.hold_return is None else round(fw.hold_return, 5),
            "reasons": reasons}


def state_after(bars_seen: int, passed: dict[int, bool]) -> State:
    """Confirmed at the first checkpoint that passed; expired once the last checkpoint is reached without one."""
    for c in CHECKPOINTS:
        if bars_seen >= c and passed.get(c):
            return "confirmed"
    return "expired" if bars_seen >= CHECKPOINTS[-1] else "waiting"


# --------------------------------------------------------------------------------- forward runs
def forward_single(strategy: Strategy, candles: dict[str, Candles], setup: Setup, lab_end: int, end: int) -> Forward:
    """A long-only Lab strategy with frozen settings over bars lab_end..end-1 (earlier bars only warm it up)."""
    res = run(strategy, candles, setup, lab_end - 1, end)
    hold = run(Hold(), candles, setup, lab_end - 1, end)
    return Forward(simple_returns(res.equity), int(res.metrics["n_trades"]), float(hold.metrics["total_return"]))


def forward_longshort(kind: ls.Kind, params: dict[str, float], closes: np.ndarray, ts: np.ndarray, s: ls.LSSetup,
                      lab_end: int, end: int) -> Forward:
    """Pairs or statistical arbitrage with frozen settings (and, for pairs, the pairs found on the bars the Lab
    saw) over bars lab_end..end-1, after costs and borrowing. The benchmark is cash."""
    px = np.asarray(closes, dtype=float)
    logp = np.log(px)
    rets = np.vstack([np.zeros((1, px.shape[1])), px[1:] / px[:-1] - 1.0])
    a = lab_end - 1
    if kind == "pairs":
        pairs, _ = ls.select_pairs(logp, 0, lab_end)
        w = ls.pair_weights(logp, pairs, a, end, params["entry_z"], params["exit_z"])
    else:
        w = ls.stat_arb_weights(rets, a, end, int(params["lookback"]), int(params["hold"]))
    r = ls._run(w, rets, ts, a, end)
    # a pair trade opens two legs: count it once, so "6 trades" means six pair trades
    trades = r.entries // 2 if kind == "pairs" else r.entries
    return Forward(r.net(s.cost_bps, s.borrow_bps_year, s.bars_per_year), trades, None)

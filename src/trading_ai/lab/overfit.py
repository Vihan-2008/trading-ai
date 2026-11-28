"""Overfitting and underfitting checks.

* Probabilistic and deflated Sharpe ratio (Bailey and Lopez de Prado): how likely the true Sharpe ratio is
  above zero, and above the best you would expect from luck alone after trying N settings.
* Probability of backtest overfitting by combinatorially symmetric cross-validation (CSCV): split the
  history into blocks, pick the best setting on half of them and see where it ranks on the other half.
* A plain-English verdict that also calls out underfitting: a model that cannot beat simply holding the
  assets, even on the data it was tuned on, has learned nothing useful.
"""

from __future__ import annotations

import itertools
import math
from typing import Any

import numpy as np

from trading_ai.lab.stats import finite, norm_cdf, norm_ppf, sharpe_per_period, skew_kurt

EULER_GAMMA = 0.5772156649015329

ROBUST = "robust"
OVERFIT = "likely overfit"
UNDERFIT = "underfit (no edge)"
MIXED = "mixed"
THIN = "not enough evidence"

ROBUST_DSR = 0.9  # deflated Sharpe a result needs before it is called robust
ROBUST_PBO = 0.3  # and the most probability of backtest overfitting it may show
PBO_LOSS_OK = 0.1  # ...unless its pick lost money on the unseen half this rarely (all settings work)

VERDICT_TEXT = {
    ROBUST: "Held up on data it was not tuned on, without signs of overfitting.",
    OVERFIT: "Looked good on the data it was tuned on but not on later data: probably fitted to noise.",
    UNDERFIT: "Did no better than simply holding, even on the data it was tuned on: the rule finds no edge here.",
    MIXED: "Some checks passed and some did not. Treat it as unproven.",
    THIN: "Too few bars or trades to judge either way.",
}


def probabilistic_sharpe(sr: float, n: int, skew: float, kurt: float, benchmark: float = 0.0) -> float | None:
    """P(true per-period Sharpe > benchmark) given an observed per-period Sharpe over n returns."""
    if n < 3:
        return None
    var = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if var <= 1e-12:
        return None
    return norm_cdf((sr - benchmark) * math.sqrt(n - 1) / math.sqrt(var))


def expected_max_sharpe(n_trials: float, sr_variance: float) -> float:
    """Expected best per-period Sharpe among n_trials independent unskilled settings whose Sharpe estimates
    vary this much (the "false strategy" bound of Bailey and Lopez de Prado)."""
    if n_trials <= 1 or sr_variance <= 0:
        return 0.0
    return math.sqrt(sr_variance) * ((1 - EULER_GAMMA) * norm_ppf(1 - 1 / n_trials)
                                      + EULER_GAMMA * norm_ppf(1 - 1 / (n_trials * math.e)))


def effective_trials(trial_returns: np.ndarray | None) -> float:
    """How many independent tries the settings amount to. Settings that move together are close to one try;
    with average correlation rho between N settings this is rho + (1 - rho) * N."""
    if trial_returns is None:
        return 1.0
    m = np.asarray(trial_returns, dtype=float)
    if m.ndim != 2 or m.shape[1] <= 1:
        return 1.0
    m = m[:, m.std(axis=0) > 1e-12]  # a setting that never trades cannot get lucky
    k = m.shape[1]
    if k <= 1 or m.shape[0] < 3:
        return float(max(1, k))
    c = np.nan_to_num(np.corrcoef(m.T))
    rho = min(1.0, max(0.0, float((c.sum() - k) / (k * (k - 1)))))
    return rho + (1.0 - rho) * k


def deflated_sharpe(best_returns: np.ndarray, trial_returns: np.ndarray | None,
                    periods_per_year: float) -> dict[str, Any]:
    """best_returns: per-period returns of the chosen setting. trial_returns: T x N returns of every setting
    that was tried (the chosen one included), or None for a single fixed setting.

    The bar the Sharpe must clear is the best that luck alone would give across the effective number of
    independent tries, using the spread a Sharpe estimate has when there is no skill (1 / (T - 1)). Using the
    spread across the tried settings instead would count real differences between rule families as luck."""
    r = np.asarray(best_returns, dtype=float)
    sr = sharpe_per_period(r)
    sk, ku = skew_kurt(r)
    n_eff = effective_trials(trial_returns)
    n_tried = 1 if trial_returns is None else int(np.asarray(trial_returns).shape[1])
    sr0 = expected_max_sharpe(n_eff, 1.0 / max(1, len(r) - 1))
    ann = math.sqrt(periods_per_year)
    return {
        "trials": n_tried,
        "effective_trials": finite(n_eff, 1),
        "sharpe": finite(sr * ann, 4),
        "luck_threshold_sharpe": finite(sr0 * ann, 4),
        "psr": finite(probabilistic_sharpe(sr, len(r), sk, ku, 0.0), 4),
        "dsr": finite(probabilistic_sharpe(sr, len(r), sk, ku, sr0), 4),
        "bars": len(r),
        "bars_needed": min_track_record(sr, sk, ku, sr0, ROBUST_DSR),
    }


def min_track_record(sr: float, skew: float, kurt: float, benchmark: float, confidence: float) -> int | None:
    """Bars of history needed before this per-period Sharpe would clear `benchmark` with this confidence
    (minimum track record length). None when the Sharpe does not beat the benchmark at all."""
    if sr <= benchmark:
        return None
    var = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if var <= 1e-12:
        return None
    n = 1.0 + var * (norm_ppf(confidence) / (sr - benchmark)) ** 2
    return int(math.ceil(n)) if math.isfinite(n) and n < 1e7 else None


def pbo_cscv(returns: np.ndarray, blocks: int = 8) -> dict[str, Any] | None:
    """returns: T x N matrix, one column per setting. None when there is too little to split."""
    m = np.asarray(returns, dtype=float)
    if m.ndim != 2 or m.shape[1] < 2 or m.shape[0] < blocks * 8 or blocks % 2:
        return None
    parts = np.array_split(np.arange(m.shape[0]), blocks)
    n = m.shape[1]
    logits: list[float] = []
    degrade: list[tuple[float, float]] = []
    for combo in itertools.combinations(range(blocks), blocks // 2):
        is_idx = np.concatenate([parts[k] for k in combo])
        oos_idx = np.concatenate([parts[k] for k in range(blocks) if k not in combo])
        is_sr = _col_sharpe(m[is_idx])
        oos_sr = _col_sharpe(m[oos_idx])
        best = int(np.argmax(is_sr))
        # rank 1 = worst ... n = best on the out-of-sample half; ties share the middle rank
        below = int(np.sum(oos_sr < oos_sr[best]))
        ties = int(np.sum(oos_sr == oos_sr[best])) - 1
        w = (below + 1 + ties / 2) / (n + 1)
        logits.append(math.log(w / (1 - w)))
        degrade.append((float(is_sr[best]), float(oos_sr[best])))
    arr = np.array(logits)
    is_best = np.array([d[0] for d in degrade])
    oos_best = np.array([d[1] for d in degrade])
    return {
        "pbo": finite(float(np.mean(arr <= 0)), 4),
        # how often the pick actually lost money on the other half: when every setting works, ranking below
        # the middle is no sign of overfitting, so PBO is read together with this
        "oos_loss_rate": finite(float(np.mean(oos_best <= 0)), 4),
        "splits": len(logits),
        "settings": n,
        "is_sharpe_of_pick": finite(float(np.mean(is_best)), 4),
        "oos_sharpe_of_pick": finite(float(np.mean(oos_best)), 4),
    }


def _col_sharpe(m: np.ndarray) -> np.ndarray:
    sd = m.std(axis=0, ddof=1)
    mu = m.mean(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(sd > 1e-12, mu / sd, 0.0)
    return np.nan_to_num(out)


def verdict(*, is_sharpe: float, oos_sharpe: float, hold_is_sharpe: float, hold_oos_sharpe: float,
            oos_trades: int, min_trades: int, oos_bars: int, min_bars: int = 40,
            pbo: float | None = None, dsr: float | None = None,
            bars_needed: int | None = None, bars_have: int | None = None,
            pbo_loss: float | None = None) -> dict[str, Any]:
    """Combine the checks into one label with the reasons behind it. Sharpe ratios are annualised."""
    reasons: list[str] = []
    if oos_bars < min_bars or oos_trades < min_trades:
        reasons.append(f"only {oos_bars} out-of-sample bars and {oos_trades} trades "
                       f"(want at least {min_bars} and {min_trades})")
        return {"label": THIN, "text": VERDICT_TEXT[THIN], "reasons": reasons}
    overfit = underfit = False
    pbo_ok = pbo is None or pbo <= ROBUST_PBO or (pbo_loss is not None and pbo_loss <= PBO_LOSS_OK)
    relaxed = pbo is not None and pbo > ROBUST_PBO and pbo_loss is not None and pbo_loss <= PBO_LOSS_OK
    if relaxed and pbo is not None and pbo <= 0.5:
        reasons.append(f"which of the settings tried ranked first was partly luck (PBO {pbo:.0%}), but the pick lost "
                       f"money on unseen data in only {pbo_loss:.0%} of splits")
    if pbo is not None and pbo > 0.5:
        if pbo_loss is not None and pbo_loss <= PBO_LOSS_OK:
            reasons.append(f"the settings tried did about equally well, so which one ranked first was luck "
                           f"(PBO {pbo:.0%}), but the pick lost money on unseen data in only {pbo_loss:.0%} of splits")
        else:
            overfit = True
            reasons.append(f"the setting that was best on one half of the history ranked in the bottom half on the "
                           f"other half {pbo:.0%} of the time (probability of backtest overfitting)")
    if is_sharpe > 0.5 and oos_sharpe <= 0:
        overfit = True
        reasons.append(f"Sharpe {is_sharpe:.2f} on the tuning data fell to {oos_sharpe:.2f} on later data")
    elif is_sharpe > 0 and oos_sharpe < 0.3 * is_sharpe:
        # Some fall-off is normal (the tuning Sharpe is the best of many). It only means overfitting when
        # what is left no longer beats simply holding.
        kept = f"kept only {max(oos_sharpe, 0) / is_sharpe:.0%} of its tuning-data Sharpe on later data"
        if oos_sharpe <= hold_oos_sharpe:
            overfit = True
            reasons.append(kept)
        else:
            reasons.append(kept + ", though still more than simply holding")
    if dsr is not None and dsr < ROBUST_DSR:
        msg = (f"after allowing for the number of settings tried, the chance its Sharpe is real is "
               f"{dsr:.0%} (deflated Sharpe; {ROBUST_DSR:.0%} wanted)")
        if bars_needed and bars_have and bars_needed > bars_have:
            msg += f"; at this Sharpe about {bars_needed} bars of history would settle it, against {bars_have} here"
        reasons.append(msg)
    if is_sharpe <= hold_is_sharpe + 0.1 and oos_sharpe <= hold_oos_sharpe:
        underfit = True
        reasons.append(f"Sharpe {is_sharpe:.2f} when tuned and {oos_sharpe:.2f} later, against "
                       f"{hold_is_sharpe:.2f} and {hold_oos_sharpe:.2f} for simply holding")
    elif is_sharpe <= 0.1:
        underfit = True
        reasons.append(f"Sharpe only {is_sharpe:.2f} even on the data it was tuned on")
    if overfit and not underfit:
        label = OVERFIT
    elif underfit and not overfit:
        label = UNDERFIT
    elif overfit and underfit:
        label = MIXED
    elif oos_sharpe < hold_oos_sharpe:
        label = MIXED
        reasons.append(f"Sharpe {oos_sharpe:.2f} on later data, below {hold_oos_sharpe:.2f} for simply holding")
    elif oos_sharpe > 0 and pbo_ok and (dsr is None or dsr >= ROBUST_DSR):
        label = ROBUST
        reasons.append(f"Sharpe {oos_sharpe:.2f} on later data against {hold_oos_sharpe:.2f} for holding")
    else:
        label = MIXED
        if not reasons:
            reasons.append(f"Sharpe {oos_sharpe:.2f} on later data, but the luck checks are not convincing")
    out: dict[str, Any] = {"label": label, "text": VERDICT_TEXT[label], "reasons": reasons}
    if label == ROBUST:  # "equal_settings": robust only because all settings worked about equally well
        out["robust_via"] = "equal_settings" if relaxed else "strict"
    return out

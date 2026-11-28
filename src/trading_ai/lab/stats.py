"""Small statistics helpers on numpy only (no scipy in this project)."""

from __future__ import annotations

import math

import numpy as np

# Engle-Granger residual ADF test, two variables, constant in the cointegrating regression (MacKinnon 2010).
EG_CRITICAL = {"1%": -3.90, "5%": -3.34, "10%": -3.04}


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


_A = (-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02,
      -3.066479806614716e01, 2.506628277459239e00)
_B = (-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01,
      -1.328068155288572e01)
_C = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00,
      4.374664141464968e00, 2.938163982698783e00)
_D = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00)


def norm_ppf(p: float) -> float:
    """Inverse standard normal CDF (Acklam's approximation, absolute error below 1.2e-9)."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be strictly between 0 and 1")
    lo = 0.02425
    if p < lo or p > 1 - lo:
        q = math.sqrt(-2.0 * math.log(p if p < lo else 1.0 - p))
        x = ((((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5])
             / ((((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1.0))
        return x if p < lo else -x
    q = p - 0.5
    r = q * q
    return ((((((_A[0] * r + _A[1]) * r + _A[2]) * r + _A[3]) * r + _A[4]) * r + _A[5]) * q
            / (((((_B[0] * r + _B[1]) * r + _B[2]) * r + _B[3]) * r + _B[4]) * r + 1.0))


def simple_returns(equity: np.ndarray) -> np.ndarray:
    e = np.asarray(equity, dtype=float)
    if len(e) < 2:
        return np.zeros(0)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(e) / e[:-1]
    return np.nan_to_num(r, nan=0.0, posinf=0.0, neginf=0.0)


def sharpe_per_period(r: np.ndarray) -> float:
    r = np.asarray(r, dtype=float)
    if len(r) < 2:
        return 0.0
    sd = float(np.std(r, ddof=1))
    return float(np.mean(r)) / sd if sd > 1e-12 else 0.0


def sharpe(r: np.ndarray, periods_per_year: float) -> float:
    return sharpe_per_period(r) * math.sqrt(periods_per_year)


def skew_kurt(r: np.ndarray) -> tuple[float, float]:
    """Sample skewness and (non-excess) kurtosis; a normal distribution gives (0, 3)."""
    r = np.asarray(r, dtype=float)
    if len(r) < 3:
        return 0.0, 3.0
    d = r - r.mean()
    m2 = float(np.mean(d**2))
    if m2 <= 1e-18:
        return 0.0, 3.0
    return float(np.mean(d**3)) / m2**1.5, float(np.mean(d**4)) / m2**2


def ols(y: np.ndarray, x: np.ndarray) -> tuple[float, float, np.ndarray]:
    """y = alpha + beta * x + resid."""
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float)
    xm, ym = x.mean(), y.mean()
    vx = float(np.sum((x - xm) ** 2))
    beta = float(np.sum((x - xm) * (y - ym)) / vx) if vx > 1e-18 else 0.0
    alpha = float(ym - beta * xm)
    return alpha, beta, y - alpha - beta * x


def adf_t(series: np.ndarray, lags: int = 1) -> float:
    """t-statistic of gamma in  d e_t = gamma * e_{t-1} + sum_k phi_k d e_{t-k} + u_t  (no constant: the
    input is a regression residual). More negative means more strongly mean-reverting."""
    e = np.asarray(series, dtype=float)
    de = np.diff(e)
    n = len(de) - lags
    if n < 10:
        return float("nan")
    cols = [e[lags:-1]] + [de[lags - k:-k] for k in range(1, lags + 1)]
    x = np.column_stack(cols)
    y = de[lags:]
    coef, *_ = np.linalg.lstsq(x, y, rcond=None)
    resid = y - x @ coef
    dof = n - x.shape[1]
    if dof <= 0:
        return float("nan")
    s2 = float(resid @ resid) / dof
    try:
        cov = s2 * np.linalg.inv(x.T @ x)
    except np.linalg.LinAlgError:
        return float("nan")
    se = math.sqrt(cov[0, 0]) if cov[0, 0] > 0 else 0.0
    return float(coef[0] / se) if se > 0 else float("nan")


def half_life(series: np.ndarray) -> float | None:
    """Bars for a deviation to halve, from  d s_t = c + lambda * s_{t-1}. None when not mean-reverting."""
    s = np.asarray(series, dtype=float)
    if len(s) < 10:
        return None
    _, lam, _ = ols(np.diff(s), s[:-1])
    if not -1.0 < lam < 0.0:
        return None
    return float(-math.log(2.0) / math.log(1.0 + lam))


def max_drawdown(values: np.ndarray) -> float:
    v = np.asarray(values, dtype=float)
    if len(v) == 0:
        return 0.0
    peak = np.maximum.accumulate(v)
    return float(np.max(1.0 - v / np.where(peak > 0, peak, 1.0)))


def finite(x: float | None, digits: int = 6) -> float | None:
    """JSON-safe rounding: NaN and infinities become None."""
    if x is None:
        return None
    xf = float(x)
    return round(xf, digits) if math.isfinite(xf) else None

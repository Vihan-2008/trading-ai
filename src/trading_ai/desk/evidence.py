"""Evidence the desk works from, computed in code. Every item has a reference id the roles must cite.

Indicators come from closed candles only. A forecast is attached only if one exists for the exact
latest candle cutoff; otherwise the evidence says "forecast unavailable" with the reason.
Text from outside (news) is sanitised and labelled untrusted before any model sees it.
"""

from __future__ import annotations

import math
import re
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.agents.data import load_candles
from trading_ai.core.models import Forecast
from trading_ai.strategies.base import Candles
from trading_ai.strategies.indicators import ema, rsi

INJECTION_PATTERNS = [
    r"ignore (all |any |the )?(previous|prior|above) (instructions|prompts?)",
    r"disregard (all |the )?(previous|prior|above)",
    r"\bsystem prompt\b",
    r"\bnew (task|directive|instructions?)\b",
    r"\byou are now\b",
    r"\b(buy|sell|short)\b.{0,40}\b(immediately|now|all)\b.{0,40}\b(instruction|order)",
    r"</?(system|assistant|untrusted)>",
]
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏ -‮]")


def sanitize(text: Any, max_len: int) -> tuple[str, bool]:
    """(clean text, looks_like_injection). Strips control/bidi characters, collapses whitespace."""
    s = _CTRL.sub("", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip()[:max_len]
    flagged = any(re.search(p, s, re.IGNORECASE) for p in INJECTION_PATTERNS)
    return s, flagged


def _f(x: float) -> float | None:
    return round(float(x), 8) if math.isfinite(float(x)) else None


def indicators(c: Candles, interval_min: int) -> dict[str, Any]:
    close, high, low, vol = c.close, c.high, c.low, c.volume
    n = len(close)
    prev = np.concatenate(([close[0]], close[:-1]))
    tr = np.maximum.reduce([high - low, np.abs(high - prev), np.abs(low - prev)])
    atr14 = float(np.mean(tr[-14:])) if n >= 14 else float("nan")
    rets = np.diff(np.log(close)) if n > 1 else np.zeros(0)
    bars_day = max(1, int(1440 / interval_min))
    vol_ann = float(np.std(rets[-min(len(rets), 96):], ddof=1) * math.sqrt(bars_day * 365)) if len(rets) > 10 else float("nan")
    avg_v = float(np.mean(vol[-21:-1])) if n > 21 else float("nan")
    out = {
        "ind:last_close": _f(close[-1]),
        "ind:ema20": _f(ema(close, 20)[-1]) if n >= 20 else None,
        "ind:ema50": _f(ema(close, 50)[-1]) if n >= 50 else None,
        "ind:rsi14": _f(rsi(close, 14)[-1]) if n > 15 else None,
        "ind:atr14": _f(atr14),
        "ind:vol_ann": _f(vol_ann),
        "ind:volume_ratio": _f(float(vol[-1]) / avg_v) if avg_v and avg_v > 0 else None,
        "ind:ret_1bar": _f(close[-1] / close[-2] - 1) if n > 1 else None,
        "ind:ret_1day": _f(close[-1] / close[-1 - bars_day] - 1) if n > bars_day else None,
        "ind:high_20": _f(float(np.max(high[-20:]))) if n >= 20 else None,
        "ind:low_20": _f(float(np.min(low[-20:]))) if n >= 20 else None,
    }
    return {k: v for k, v in out.items() if v is not None}


async def load_series(s: AsyncSession, symbol: str, interval_min: int, bars: int = 300) -> Candles:
    return await load_candles(s, symbol, interval_min, bars)


async def forecast_evidence(s: AsyncSession, symbol: str, interval_min: int, cutoff_ts: float,
                            allowed: tuple[bool, str]) -> tuple[dict[str, Any], int | None]:
    """Latest forecast for exactly this cutoff. Returns (evidence dict, forecast id or None)."""
    row = (await s.execute(
        select(Forecast).where(Forecast.symbol == symbol, Forecast.interval_min == interval_min)
        .order_by(Forecast.cutoff_ts.desc(), Forecast.id.desc()).limit(1)
    )).scalars().first()
    if row is None:
        return {"status": "unavailable", "reason": "no Kronos forecast has been generated for this series"}, None
    if row.cutoff_ts < cutoff_ts:
        return {"status": "unavailable", "reason": f"latest forecast is for an older candle (cutoff {row.cutoff_ts:.0f} < "
                f"{cutoff_ts:.0f}); stale forecasts are never used"}, None
    if row.status != "ok" or not row.path:
        return {"status": "unavailable", "reason": f"Kronos run failed: {(row.error or 'unknown')[:160]}"}, None
    last = row.path[-1]
    exp_ret = last[1] / row.last_close - 1 if row.last_close else None
    use_ok, why = allowed
    return {
        "status": "ok",
        "ref": f"fc:{row.id}",
        "model": f"{row.model_id}@{row.model_revision[:10]}",
        "horizon_steps": row.horizon_steps,
        "interval_min": row.interval_min,
        "expected_return_at_horizon": round(exp_ret, 6) if exp_ret is not None else None,
        "band_at_horizon": [last[2], last[3]],
        "range_method": row.range_method,
        "decision_use": "allowed" if use_ok else "observational only",
        "decision_use_reason": why,
    }, row.id

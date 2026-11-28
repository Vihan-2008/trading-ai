"""Forecast service: one Kronos forecast per (symbol, interval, closed-candle cutoff, horizon, model).

Reads closed candles from the `candles` table, validates them, and writes `forecasts` rows. A failed
model call is recorded as status="failed" with the error so the UI can say "forecast unavailable";
no fallback or synthetic forecast is ever written. Model inference runs in a worker thread so the
event loop (and heartbeats) stay responsive.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import select

from trading_ai.core.db import SessionFactory, insert_ignore
from trading_ai.core.models import Candle, Forecast
from trading_ai.core.ops import beat
from trading_ai.forecast.candles import Validated, validate_closed

log = logging.getLogger(__name__)

SERVICE_NAME = "forecast"
KEY_COLUMNS = ("symbol", "interval_min", "cutoff_ts", "horizon_steps", "model_id", "model_revision")
_SECRETISH = re.compile(r"(hf_[A-Za-z0-9]{8,}|(?i:token|key|secret|password)=[^\s&]+)")


class Runner(Protocol):
    model_id: str
    model_revision: str
    tokenizer_id: str
    tokenizer_revision: str
    code_revision: str
    max_context: int

    def available(self) -> tuple[bool, str]: ...

    def predict(
        self, v: Validated, horizon_steps: int, samples: int = 8, T: float = 1.0,
        top_p: float = 0.9, seed: int = 0,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Target:
    symbol: str
    interval_min: int
    horizon_steps: int
    context_bars: int


def _clean_error(exc: BaseException) -> str:
    msg = f"{type(exc).__name__}: {exc}"
    return _SECRETISH.sub("[redacted]", msg)[:500]


class ForecastService:
    def __init__(
        self,
        cfg: Any,
        sf: SessionFactory,
        runner: Runner,
        targets: list[tuple[str, int, int, int]],
        clock: Callable[[], float] = time.time,
        samples: int = 8,
        temperature: float = 1.0,
        top_p: float = 0.9,
        min_bars: int | None = None,
    ) -> None:
        self.cfg = cfg
        self.sf = sf
        self.runner = runner
        self.targets = [Target(*t) for t in targets]
        self.clock = clock
        self.samples = samples
        self.temperature = temperature
        self.top_p = top_p
        self.min_bars = min_bars

    async def _load(self, t: Target) -> Validated | str:
        limit = t.context_bars + 4  # room for an unclosed last bar and exact duplicates
        async with self.sf() as s:
            rows = (
                await s.execute(
                    select(Candle)
                    .where(Candle.symbol == t.symbol, Candle.interval_min == t.interval_min)
                    .order_by(Candle.ts.desc())
                    .limit(limit)
                )
            ).scalars().all()
        rows = list(reversed(rows))
        res = validate_closed(
            [r.ts for r in rows], [r.open for r in rows], [r.high for r in rows],
            [r.low for r in rows], [r.close for r in rows], [r.volume for r in rows],
            interval_min=t.interval_min, now=self.clock(),
            min_bars=self.min_bars if self.min_bars is not None else t.context_bars,
        )
        if isinstance(res, Validated):
            return res.tail(t.context_bars)
        return res

    async def _exists(self, key: dict[str, Any]) -> bool:
        async with self.sf() as s:
            q = select(Forecast.id).where(*(getattr(Forecast, k) == v for k, v in key.items()))
            return (await s.execute(q.limit(1))).first() is not None

    async def step(self) -> dict[str, Any]:
        ok, reason = self.runner.available()
        if not ok:
            await beat(self.sf, SERVICE_NAME, status="unavailable", info={"reason": reason})
            return {"available": False, "reason": reason}
        r = self.runner
        counts: dict[str, Any] = {"computed": 0, "failed": 0, "existing": 0, "invalid": {}}
        for t in self.targets:
            v = await self._load(t)
            if isinstance(v, str):
                counts["invalid"][f"{t.symbol}/{t.interval_min}m"] = v
                continue
            key = {
                "symbol": t.symbol, "interval_min": t.interval_min, "cutoff_ts": v.cutoff_ts,
                "horizon_steps": t.horizon_steps, "model_id": r.model_id,
                "model_revision": r.model_revision,
            }
            if await self._exists(key):
                counts["existing"] += 1
                continue
            row: dict[str, Any] = {
                **key,
                "tokenizer_id": r.tokenizer_id, "tokenizer_revision": r.tokenizer_revision,
                "code_revision": r.code_revision, "context_len": len(v),
                "sample_count": self.samples,
            }
            seed = int(v.cutoff_ts) % (2**31 - 1)
            try:
                out = await asyncio.to_thread(
                    r.predict, v, t.horizon_steps, self.samples, self.temperature, self.top_p, seed
                )
                row.update(
                    status="ok", path=out["path"], last_close=out["last_close"],
                    range_method=out["range_method"][:200], params=out.get("params"),
                    context_len=int(out.get("context_len", len(v))),
                    sample_count=int(out.get("sample_count", self.samples)), error=None,
                )
                counts["computed"] += 1
            except Exception as exc:
                log.warning("forecast failed for %s/%sm: %s", t.symbol, t.interval_min,
                            type(exc).__name__)
                row.update(
                    status="failed", path=None, last_close=float(v.close[-1]), range_method=None,
                    params={"T": self.temperature, "top_p": self.top_p, "seed": seed},
                    error=_clean_error(exc),
                )
                counts["failed"] += 1
            row["generated_at"] = self.clock()
            async with self.sf() as s:
                await insert_ignore(s, Forecast, row, KEY_COLUMNS)
                await s.commit()
        await beat(self.sf, SERVICE_NAME, status="ok", info=counts)
        return {"available": True, **counts}

    async def run_forever(self, poll_seconds: float = 60.0) -> None:
        while True:
            try:
                await self.step()
            except Exception as exc:
                log.exception("forecast step failed")
                await beat(self.sf, SERVICE_NAME, status="error", info={"error": _clean_error(exc)})
            await asyncio.sleep(poll_seconds)

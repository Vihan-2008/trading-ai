"""One entry point for every lab tool, shared by the API and the command line.

Requests are validated with bounds; in the app only one job runs at a time (the work is CPU-bound and the
server is small) and the page polls for the result; the heavy part runs in a worker thread; the database is
only ever read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from trading_ai.core.models import Book, BookPosition
from trading_ai.lab import longshort, montecarlo, tuning
from trading_ai.lab.data import (
    BARS_PER_YEAR,
    MIN_HISTORY,
    LabError,
    align_days,
    canonical,
    cost_bps,
    load_daily,
    one_market,
    require,
    symbols_with_history,
)
from trading_ai.lab.sim import Setup, lab_limits
from trading_ai.lab.strategies import LAB_STRATEGIES, build, describe, strategy_class
from trading_ai.markets.fees import FeeSchedules
from trading_ai.risk.limits import RiskLimits

log = logging.getLogger(__name__)

Tool = Literal["backtest", "walk_forward", "sensitivity", "learn", "montecarlo", "pairs", "stat_arb"]
TOOLS: dict[str, str] = {
    "backtest": "Moving-average crossover (or another rule) with fixed settings, against simply holding.",
    "walk_forward": "Re-tune on past data, test on the next stretch, repeat; with overfitting checks.",
    "sensitivity": "How much the result changes when the settings or the costs are nudged.",
    "learn": "Try every rule family with walk-forward and keep one only if it passes every check.",
    "montecarlo": "Simulated range of outcomes for a book's holdings or a set of symbols.",
    "pairs": "Pairs trading: hold two related symbols long and short while their spread is stretched.",
    "stat_arb": "Statistical arbitrage: buy recent laggards and short recent leaders in equal money.",
}
MAX_SYMBOLS = 30
DEFAULT_UNIVERSE = 8  # symbols used when none are given


class LabBusy(RuntimeError):
    """Another lab job is running."""


class LabRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    tool: Tool
    symbols: list[str] = Field(default_factory=list, max_length=MAX_SYMBOLS)
    market: Literal["crypto", "us", "in"] | None = None
    strategy: str = "ma_crossover"
    params: dict[str, float] = Field(default_factory=dict, max_length=12)
    grid: dict[str, list[float]] | None = Field(None, max_length=6)
    folds: int = Field(4, ge=2, le=8)
    anchored: bool = True
    pair: list[str] | None = Field(None, min_length=2, max_length=2)
    book: str | None = Field(None, pattern=r"^(investing|trading):(crypto|us|in)$")
    horizon: int = Field(21, ge=1, le=montecarlo.MAX_HORIZON)
    paths: int = Field(5000, ge=100, le=montecarlo.MAX_PATHS)
    block: float = Field(5.0, ge=1.0, le=60.0)
    lookback: int | None = Field(None, ge=60, le=5000)
    seed: int = Field(7, ge=0, le=2**31 - 1)

    @field_validator("strategy")
    @classmethod
    def _known(cls, v: str) -> str:
        strategy_class(v)
        return v

    @field_validator("grid")
    @classmethod
    def _grid(cls, v: dict[str, list[float]] | None) -> dict[str, list[float]] | None:
        if v is not None and any(not 1 <= len(xs) <= 12 for xs in v.values()):
            raise ValueError("each grid setting takes 1 to 12 values")
        return v


PAPER_NOTE = ("Research on past prices only. It does not place orders or change any book, and past results do "
              "not predict future returns.")


@dataclass
class Job:
    id: int
    tool: str
    request: dict[str, Any]
    started: float
    status: str = "running"  # running | done | error
    finished: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "tool": self.tool, "request": self.request, "status": self.status,
                "started": self.started, "finished": self.finished, "result": self.result, "error": self.error}


class _State:
    busy = False
    seq = 0
    job: Job | None = None
    task: asyncio.Task[None] | None = None


_state = _State()


def options() -> dict[str, Any]:
    return {"tools": TOOLS, "strategies": describe(), "bars_per_year": BARS_PER_YEAR,
            "max_symbols": MAX_SYMBOLS, "min_history": MIN_HISTORY}


def last_job() -> dict[str, Any] | None:
    return _state.job.view() if _state.job else None


def _finish(out: dict[str, Any], t0: float) -> dict[str, Any]:
    out["elapsed_s"] = round(time.time() - t0, 2)
    out["generated_at"] = time.time()
    out["paper_note"] = PAPER_NOTE
    return out


async def run_tool(sf: Callable[[], Any], req: LabRequest, limits: RiskLimits,
                   fees: FeeSchedules | None) -> dict[str, Any]:
    """Run one lab job to the end (the command line). LabError for a request the data cannot answer."""
    t0 = time.time()
    job = await _prepare(sf, req, limits, fees or FeeSchedules())
    return _finish(await asyncio.to_thread(job), t0)


async def start_job(sf: Callable[[], Any], req: LabRequest, limits: RiskLimits,
                    fees: FeeSchedules | None) -> dict[str, Any]:
    """Check the request and read its data now (so a bad request fails at once), then run the CPU-bound part
    in the background. One job at a time: LabBusy while another runs."""
    if _state.busy:
        raise LabBusy("another lab job is running; wait for it to finish")
    _state.busy = True
    try:
        t0 = time.time()
        fn = await _prepare(sf, req, limits, fees or FeeSchedules())
    except BaseException:
        _state.busy = False
        raise
    _state.seq += 1
    job = Job(_state.seq, req.tool, req.model_dump(exclude_defaults=True), t0)
    _state.job = job

    async def work() -> None:
        try:
            job.result = _finish(await asyncio.to_thread(fn), t0)
            job.status = "done"
        except LabError as e:
            job.status, job.error = "error", str(e)
        except Exception as e:  # a bug, not a bad request: keep the app up and say so
            log.exception("lab job %s failed", job.id)
            job.status, job.error = "error", f"the job failed unexpectedly ({type(e).__name__})"
        finally:
            job.finished = time.time()
            _state.busy = False

    _state.task = asyncio.create_task(work())
    return job.view()


async def _prepare(sf: Callable[[], Any], req: LabRequest, limits: RiskLimits,
                   fees: FeeSchedules) -> Callable[[], dict[str, Any]]:
    """Read everything the job needs, then return the CPU-bound part to run off the event loop."""
    if req.tool == "montecarlo":
        return await _prepare_montecarlo(sf, req)
    async with sf() as s:
        symbols = [canonical(x, req.market) for x in req.symbols]
        if not symbols:
            symbols = await _default_universe(s, req.market)
        market = one_market(symbols)
        raw = await load_daily(s, symbols)
    require(raw, symbols)
    ts, candles = align_days(raw)
    n = len(next(iter(candles.values())))
    if n < MIN_HISTORY:
        raise LabError(f"the symbols share only {n} trading days; need {MIN_HISTORY}")
    setup = Setup(market, tuple(sorted(candles)), BARS_PER_YEAR[market], cost_bps(market, fees),
                  lab_limits(limits, len(candles)))
    if req.tool in ("pairs", "stat_arb"):
        syms = tuple(sorted(candles))
        ls = longshort.setup_for(market, syms, BARS_PER_YEAR[market], cost_bps(market, fees))
        closes = np.column_stack([candles[x].close for x in syms])
        kind: longshort.Kind = "pairs" if req.tool == "pairs" else "stat_arb"
        return lambda: longshort.walk_forward(kind, closes, ts, ls, folds=req.folds, anchored=req.anchored)
    cls = strategy_class(req.strategy)
    if req.tool == "backtest":
        strat = build(req.strategy, req.params)
        return lambda: tuning.backtest(strat, candles, setup)
    if req.tool == "walk_forward":
        return lambda: tuning.walk_forward(cls, candles, setup, grid=req.grid, folds=req.folds,
                                           anchored=req.anchored)
    if req.tool == "sensitivity":
        pair = (req.pair[0], req.pair[1]) if req.pair else None
        return lambda: tuning.sensitivity(cls, req.params, candles, setup, pair=pair)
    return lambda: tuning.learn(candles, setup, list(LAB_STRATEGIES.values()), folds=min(req.folds, 3))


async def _default_universe(s: Any, market: str | None) -> list[str]:
    if market is None:
        raise LabError("give symbols, or a market (crypto, us or in) to use its longest histories")
    have = (await symbols_with_history(s))[market]
    if not have:
        raise LabError(f"no {market} symbol has {MIN_HISTORY} or more daily bars stored")
    return [sym for sym, _ in have[:DEFAULT_UNIVERSE]]


async def _prepare_montecarlo(sf: Callable[[], Any], req: LabRequest) -> Callable[[], dict[str, Any]]:
    async with sf() as s:
        title = ""
        if req.book:
            weights, title = await _book_weights(s, req.book)
        else:
            if not req.symbols:
                raise LabError("pick a book, or give the symbols to simulate (held in equal parts)")
            syms = [canonical(x, req.market) for x in req.symbols]
            one_market(syms)
            weights = {x: 1.0 / len(syms) for x in syms}
            title = "equal parts of " + ", ".join(syms)
        market = one_market(weights)
        raw = await load_daily(s, list(weights))
    require(raw, list(weights), montecarlo.MIN_RETURNS + 1)
    ts, candles = align_days(raw)
    closes = {k: c.close for k, c in candles.items()}

    def job() -> dict[str, Any]:
        out = montecarlo.simulate(closes, ts, weights, horizon=req.horizon, paths=req.paths,
                                  mean_block=req.block, seed=req.seed, bars_per_year=BARS_PER_YEAR[market],
                                  lookback=req.lookback)
        out["portfolio"] = title
        out["market"] = market
        return out

    return job


async def _book_weights(s: Any, book_id: str) -> tuple[dict[str, float], str]:
    """Each holding's share of the book's value, at the last stored daily close (negative for a short)."""
    book = await s.get(Book, book_id)
    if book is None:
        raise LabError(f"there is no {book_id} book")
    pos = [p for p in (await s.execute(select(BookPosition).where(BookPosition.book_id == book_id))).scalars()
           if p.qty != 0]
    if not pos:
        raise LabError(f"the {book_id} book holds nothing at the moment")
    marks = await load_daily(s, [p.symbol for p in pos])
    missing = [p.symbol for p in pos if p.symbol not in marks]
    if missing:
        raise LabError(f"no daily prices stored for {', '.join(missing)}")
    values = {p.symbol: p.qty * float(marks[p.symbol].close[-1]) for p in pos}
    equity = float(book.cash) + sum(values.values())
    if equity <= 0:
        raise LabError(f"the {book_id} book has no value to simulate")
    return {k: v / equity for k, v in values.items()}, f"the {book_id} book ({book.currency} {equity:,.0f})"

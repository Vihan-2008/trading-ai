"""One research cycle: run the Lab on a schedule, record every run, and walk findings through the gate.

* Scheduled runs: each family (tool x market x symbol set) at most once every 7 days, with the Lab's default
  grid on the market's longest daily histories. One run per step, so the small server is never busy for long.
* A run that passes lab/gate.candidate() becomes a candidate finding with its settings and its last bar
  frozen. One live finding per family; an expired family is locked out for 90 new bars.
* Candidates are checked on bars after their last bar at 60, 90 and 120 new bars (lab/gate.py), and become
  confirmed or expired.
* Confirmed findings of long-only tools trade on paper in the market's lab book (research/live.py).

Writes lab_trials and lab_findings here. Never touches books, balances or the limits files.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from sqlalchemy import func, select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import LabFinding, LabTrial
from trading_ai.core.timeutil import now_ts
from trading_ai.lab import gate, tuning
from trading_ai.lab import longshort as ls
from trading_ai.lab.data import (
    BARS_PER_YEAR,
    DAY,
    MIN_HISTORY,
    align_days,
    cost_bps,
    load_daily,
    symbols_with_history,
)
from trading_ai.lab.overfit import OVERFIT, UNDERFIT
from trading_ai.lab.sim import Setup, lab_limits
from trading_ai.lab.stats import finite
from trading_ai.lab.strategies import LAB_STRATEGIES
from trading_ai.markets.fees import FeeSchedules
from trading_ai.research.live import LabTrader
from trading_ai.risk.limits import RiskLimits
from trading_ai.strategies.base import Candles

log = logging.getLogger(__name__)

MARKETS = ("crypto", "us")  # markets with a trading book; India is investing-only
TOOLS = ("ma_crossover", "trend_following", "mean_reversion", "pairs", "stat_arb")
LONGSHORT = ("pairs", "stat_arb")
UNIVERSE = 8  # the market's longest daily histories, as the Lab's default
RERUN_DAYS = 7.0
YEAR = 365 * DAY
LIVE = ("candidate", "confirmed", "active")


def family_of(tool: str, market: str, symbols: list[str]) -> str:
    h = hashlib.sha1(",".join(sorted(symbols)).encode()).hexdigest()[:10]
    return f"{tool}:{market}:{h}"


def params_hash(params: dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]


@dataclass
class Data:
    ts: np.ndarray
    candles: dict[str, Candles]
    setup: Setup
    ls_setup: ls.LSSetup | None

    @property
    def closes(self) -> np.ndarray:
        return np.column_stack([self.candles[s].close for s in self.setup.symbols])


def run_lab(tool: str, d: Data) -> dict[str, Any]:
    """The Lab's walk-forward for one tool, with its default grid and 4 folds (CPU-bound)."""
    if tool in LONGSHORT:
        assert d.ls_setup is not None
        return ls.walk_forward("pairs" if tool == "pairs" else "stat_arb", d.closes, d.ts, d.ls_setup)
    return tuning.walk_forward(LAB_STRATEGIES[tool], d.candles, d.setup, folds=4)


def forward_of(tool: str, params: dict[str, Any], d: Data, lab_end: int, end: int) -> gate.Forward:
    """A frozen finding (tool and settings) over bars lab_end..end-1 of d."""
    if tool in LONGSHORT:
        assert d.ls_setup is not None
        kind: ls.Kind = "pairs" if tool == "pairs" else "stat_arb"
        return gate.forward_longshort(kind, params, d.closes, d.ts, d.ls_setup, lab_end, end)
    return gate.forward_single(LAB_STRATEGIES[tool](params), d.candles, d.setup, lab_end, end)


class Research:
    def __init__(self, sf: SessionFactory, limits: RiskLimits, fees: FeeSchedules | None = None,
                 clock: Callable[[], float] = now_ts, max_runs: int = 1):
        self.sf = sf
        self.limits = limits
        self.fees = fees or FeeSchedules()
        self.clock = clock
        self.max_runs = max_runs
        self.live = LabTrader(sf, limits, self.data, clock)

    # ----------------------------------------------------------------------------------------- data
    async def universe(self, market: str) -> list[str]:
        async with self.sf() as s:
            have = (await symbols_with_history(s, MIN_HISTORY))[market]
        return sorted(sym for sym, _ in have[:UNIVERSE])

    async def data(self, market: str, symbols: list[str]) -> Data | None:
        async with self.sf() as s:
            raw = await load_daily(s, symbols)
        if len(raw) != len(symbols):
            return None
        ts, candles = align_days(raw)
        keep = int(np.searchsorted(ts, self.clock() - DAY, side="right"))  # only days that have closed
        ts = ts[:keep]
        candles = {k: Candles(c.ts[:keep], c.open[:keep], c.high[:keep], c.low[:keep], c.close[:keep],
                              c.volume[:keep]) for k, c in candles.items()}
        if len(ts) < MIN_HISTORY:
            return None
        syms = tuple(sorted(candles))
        cost = cost_bps(market, self.fees)
        setup = Setup(market, syms, BARS_PER_YEAR[market], cost, lab_limits(self.limits, len(syms)))
        lss = ls.setup_for(market, syms, BARS_PER_YEAR[market], cost) if market in ls.BORROW_BPS_YEAR else None
        return Data(ts, candles, setup, lss)

    # ---------------------------------------------------------------------------------------- cycle
    async def step(self) -> dict[str, Any]:
        checked = await self.check_findings()
        live = await self.live.step()
        ran = await self.run_due()
        return {"checked": checked, "ran": ran, "live": live}

    async def families_tried(self) -> int:
        async with self.sf() as s:
            n = await s.scalar(select(func.count(func.distinct(LabTrial.family)))
                               .where(LabTrial.created_at >= self.clock() - YEAR, LabTrial.source == "scheduled"))
        return int(n or 0)

    async def due(self) -> list[tuple[str, str, list[str]]]:
        """(tool, market, symbols) whose family has not run in the last 7 days, oldest first."""
        out: list[tuple[float, str, str, list[str]]] = []
        for market in MARKETS:
            syms = await self.universe(market)
            for tool in TOOLS:
                need = 2 if tool == "pairs" else 4 if tool == "stat_arb" else 1
                if len(syms) < need:
                    continue
                fam = family_of(tool, market, syms)
                async with self.sf() as s:
                    last = await s.scalar(select(func.max(LabTrial.created_at)).where(LabTrial.family == fam))
                if last is None or last <= self.clock() - RERUN_DAYS * DAY:
                    out.append((float(last or 0.0), tool, market, syms))
        out.sort(key=lambda x: x[0])
        return [(t, m, s) for _, t, m, s in out]

    async def run_due(self) -> list[dict[str, Any]]:
        done: list[dict[str, Any]] = []
        for tool, market, syms in (await self.due())[: self.max_runs]:
            d = await self.data(market, syms)
            if d is None:
                continue
            try:
                result = await asyncio.to_thread(run_lab, tool, d)
            except Exception as e:  # a LabError on thin data, or a bug: record nothing, try again next week
                log.warning("scheduled lab run %s/%s failed: %s", tool, market, e)
                result = None
            done.append(await self.record(tool, market, syms, d, result))
        return done

    async def record(self, tool: str, market: str, syms: list[str], d: Data,
                     result: dict[str, Any] | None) -> dict[str, Any]:
        """Write the trial; create a candidate when it passes and the family is free; count bad re-runs."""
        fam = family_of(tool, market, syms)
        now = self.clock()
        t0 = float(d.ts[-1])
        v = (result or {}).get("verdict") or {}
        label = str(v.get("label") or "failed")
        m = await self.families_tried() + (0 if await self._seen(fam) else 1)
        cand = gate.candidate(result, m) if result else {"ok": False, "reasons": ["the run failed"]}
        async with self.sf() as s:
            trial = LabTrial(
                family=fam, tool=tool, market=market, symbols=syms, source="scheduled", last_bar_ts=t0,
                bars=len(d.ts), label=label, robust_via=v.get("robust_via"),
                params=(result or {}).get("final_params"),
                dsr=finite(((result or {}).get("deflated_sharpe") or {}).get("dsr"), 4),
                holdout_sharpe=finite(((result or {}).get("holdout") or {}).get("sharpe"), 3),
                summary={"out_of_sample": (result or {}).get("out_of_sample"), "holdout": (result or {}).get("holdout"),
                         "reasons": v.get("reasons"), "gate": cand["reasons"]},
                created_at=now)
            s.add(trial)
            await s.flush()
            live = (await s.execute(select(LabFinding).where(LabFinding.family == fam, LabFinding.state.in_(LIVE))
                                    .order_by(LabFinding.id.desc()))).scalars().first()
            made: LabFinding | None = None
            if live is not None:
                if live.state in ("confirmed", "active"):
                    live.bad_reruns = live.bad_reruns + 1 if label in (OVERFIT, UNDERFIT) else 0
                    live.updated_at = now
            elif cand["ok"] and result is not None and not await self._locked(s, fam, d.ts):
                key = f"{fam}:{int(t0)}"
                if await s.scalar(select(LabFinding.id).where(LabFinding.key == key)) is None:
                    dd = ((result.get("out_of_sample") or {}).get("max_drawdown"))
                    made = LabFinding(
                        key=key, family=fam, trial_id=trial.id, tool=tool, market=market, symbols=syms,
                        params=dict(result["final_params"]), params_hash=params_hash(result["final_params"]),
                        t0=t0, state="candidate", checks={}, wf_max_drawdown=finite(abs(dd), 4) if dd is not None else None,
                        created_at=now, updated_at=now)
                    s.add(made)
                    await s.flush()
                    trial.finding_id = made.id
            await s.commit()
        return {"family": fam, "label": label, "candidate": made.id if made else None, "gate": cand["reasons"]}

    async def _seen(self, fam: str) -> bool:
        async with self.sf() as s:
            return await s.scalar(select(LabTrial.id).where(LabTrial.family == fam,
                                                            LabTrial.created_at >= self.clock() - YEAR).limit(1)) is not None

    async def _locked(self, s: Any, fam: str, ts: np.ndarray) -> bool:
        """An expired or demoted finding locks its family out until 90 new bars have closed after it ended."""
        last = (await s.execute(select(LabFinding).where(LabFinding.family == fam,
                                                         LabFinding.state.in_(("expired", "demoted")))
                                .order_by(LabFinding.id.desc()))).scalars().first()
        if last is None or last.ended_bar_ts is None:
            return False
        return int(np.sum(ts > last.ended_bar_ts)) < gate.LOCKOUT_BARS

    async def check_findings(self) -> list[dict[str, Any]]:
        """Run each candidate's frozen settings on the bars after its last bar, at the checkpoints reached."""
        async with self.sf() as s:
            ids = [f.id for f in (await s.execute(select(LabFinding).where(LabFinding.state == "candidate")))
                   .scalars()]
        out = []
        for fid in ids:
            r = await self.check_one(fid)
            if r:
                out.append(r)
        return out

    async def check_one(self, fid: int) -> dict[str, Any] | None:
        async with self.sf() as s:
            f = await s.get(LabFinding, fid)
            if f is None or f.state != "candidate":
                return None
            d = await self.data(f.market, list(f.symbols))
            if d is None:
                return None
            lab_end = int(np.searchsorted(d.ts, f.t0, side="right"))
            bars = len(d.ts) - lab_end
            checks = dict(f.checks or {})
            tool, params = f.tool, dict(f.params)
            for c in gate.CHECKPOINTS:
                if bars < c or str(c) in checks:
                    continue
                fw = await asyncio.to_thread(forward_of, tool, params, d, lab_end, lab_end + c)
                checks[str(c)] = gate.check(fw)
                if checks[str(c)]["pass"]:
                    break
            st = gate.state_after(bars, {int(k): bool(v["pass"]) for k, v in checks.items()})
            state = "candidate" if st == "waiting" else st
            if checks == (f.checks or {}) and state == f.state:
                return None
            now = self.clock()
            f.checks, f.state, f.updated_at = checks, state, now
            if state == "confirmed":
                f.confirmed_at = now
                f.reason = "confirmed on bars the Lab never saw"
                if tool == "pairs":  # trade exactly the pairs the forward test traded
                    found, _ = ls.select_pairs(np.log(d.closes), 0, lab_end)
                    f.pairs = ls.freeze_pairs(found, d.setup.symbols)
            elif state == "expired":
                f.ended_at, f.ended_bar_ts = now, float(d.ts[lab_end + gate.CHECKPOINTS[-1] - 1])
                f.reason = "not confirmed within 120 new bars"
            await s.commit()
            return {"finding": fid, "state": state, "bars": bars}

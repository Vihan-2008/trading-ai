"""The research service: scheduled Lab runs are recorded, a planted edge becomes a candidate and is confirmed on
bars the Lab never saw, families are not re-run within a week, and expired families are locked out."""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
from sqlalchemy import select

from trading_ai.core.models import Candle, LabFinding, LabTrial
from trading_ai.lab import gate
from trading_ai.lab.data import DAILY, DAY
from trading_ai.research.cycle import TOOLS, Research, family_of

SRC = Path(__file__).resolve().parents[1] / "src" / "trading_ai"
SYMS = [f"US:{c}" for c in "ABCDEF"]
T0 = 1.7e9 - (1.7e9 % DAY)


def reversal_closes(n: int, seed: int = 30_001) -> np.ndarray:
    """Six symbols with a planted one-day cross-sectional reversal (the stat-arb fixture of tests/test_lab.py)."""
    rng = np.random.default_rng(seed)
    e = rng.normal(0, 0.02, (n, 6))
    r = e.copy()
    r[1:] -= 0.4 * (e[:-1] - e[:-1].mean(axis=1, keepdims=True))
    return 100 * np.cumprod(1 + r, axis=0)


async def store(sf, closes: np.ndarray, start: int = 0) -> None:
    async with sf() as s:
        for i in range(start, len(closes)):
            for j, sym in enumerate(SYMS):
                c = float(closes[i, j])
                o = float(closes[i - 1, j]) if i else c
                s.add(Candle(symbol=sym, interval_min=DAILY, ts=T0 + i * DAY, open=o, high=max(o, c) * 1.001,
                             low=min(o, c) * 0.999, close=c, volume=1.0))
        await s.commit()


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


async def test_planted_reversal_becomes_a_candidate_then_confirmed(sf, limits):
    closes = reversal_closes(900 + 130)
    await store(sf, closes[:900])
    clock = Clock(T0 + 900 * DAY + 3600)  # bar 899 has closed
    r = Research(sf, limits, clock=clock, max_runs=len(TOOLS))
    ran = await r.run_due()
    assert sorted(x["family"].split(":")[0] for x in ran) == sorted(TOOLS)
    async with sf() as s:
        trials = (await s.execute(select(LabTrial))).scalars().all()
        found = (await s.execute(select(LabFinding))).scalars().all()
    assert len(trials) == len(TOOLS) and all(t.source == "scheduled" and t.last_bar_ts == T0 + 899 * DAY for t in trials)
    sa = [f for f in found if f.tool == "stat_arb"]
    assert len(sa) == 1 and sa[0].state == "candidate" and sa[0].t0 == T0 + 899 * DAY
    frozen = dict(sa[0].params)

    # not re-run within a week, and nothing to check yet
    assert await r.run_due() == [] and await r.check_findings() == []

    await store(sf, closes, start=900)  # 130 new bars the Lab never saw
    clock.t = T0 + 1030 * DAY + 3600
    out = await r.check_findings()
    async with sf() as s:
        f = await s.get(LabFinding, sa[0].id)
    assert out and f.state == "confirmed" and f.confirmed_at is not None
    assert dict(f.params) == frozen and "60" in f.checks and f.checks["60"]["pass"]

    # a week later the family runs again but a live finding blocks a second candidate
    clock.t += 8 * DAY
    again = await r.run_due()
    assert any(x["family"] == sa[0].family for x in again)
    async with sf() as s:
        assert len((await s.execute(select(LabFinding).where(LabFinding.family == sa[0].family))).scalars().all()) == 1


async def test_expired_family_is_locked_out_for_90_bars(sf, limits):
    closes = reversal_closes(1000)
    await store(sf, closes)
    clock = Clock(T0 + 1000 * DAY + 3600)
    r = Research(sf, limits, clock=clock)
    fam = family_of("stat_arb", "us", SYMS)
    async with sf() as s:
        s.add(LabFinding(key=f"{fam}:1", family=fam, trial_id=0, tool="stat_arb", market="us", symbols=SYMS,
                         params={"lookback": 1.0, "hold": 1.0}, params_hash="x", t0=T0, state="expired", checks={},
                         created_at=0, updated_at=0, ended_bar_ts=T0 + 950 * DAY))
        await s.commit()
    d = await r.data("us", SYMS)
    async with sf() as s:
        assert await r._locked(s, fam, d.ts)  # only 49 bars since it ended
        later = np.append(d.ts, d.ts[-1] + DAY * np.arange(1, 42))  # 41 more: 90 since it ended
        assert not await r._locked(s, fam, later)


def test_research_is_isolated():
    """research may use the Lab, but nothing that trades may import research or the Lab."""
    for pkg in ("desk", "modes", "risk", "orchestrator", "agents", "llm"):
        for f in (SRC / pkg).rglob("*.py"):
            tree = ast.parse(f.read_text(encoding="utf-8"))
            mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
                a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            assert not any(m.startswith(("trading_ai.research", "trading_ai.lab")) for m in mods), f
    tree = ast.parse((SRC / "research" / "cycle.py").read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not names & {"Book", "BookPosition", "PaperOrder", "PaperFill", "ProtectiveOrder", "CashMovement"}


def test_checkpoints_and_bar_match_the_doc():
    assert gate.CHECKPOINTS == (60, 90, 120) and gate.LOCKOUT_BARS == 90 and gate.MIN_FAMILIES == 15


async def test_findings_endpoint_lists_runs_and_findings(sf, limits, cfg):
    import httpx

    from tests.test_lab import _app

    closes = reversal_closes(900)
    await store(sf, closes)
    await Research(sf, limits, clock=Clock(T0 + 900 * DAY + 3600), max_runs=len(TOOLS)).run_due()
    app = _app(cfg, sf)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/v2/lab/findings")
    assert r.status_code == 200
    body = r.json()
    assert len(body["runs"]) == len(TOOLS) and any(f["tool"] == "stat_arb" and f["state"] == "candidate"
                                                    for f in body["findings"])

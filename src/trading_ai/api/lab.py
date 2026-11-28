"""Strategy Lab endpoints under /api/v2/lab. Research reads stored prices and books and never changes them.
POST /run is still a mutation as far as the v2 guard is concerned (header, JSON, same origin), because a job
costs CPU. POST /mode switches paper trading of confirmed findings on (auto) or off for a market: a request the
ledger applies (it closes the Lab's holdings and sweeps their cash back when off)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    Book,
    BookPosition,
    BorrowCharge,
    LabFinding,
    LabPosition,
    LabTrial,
)
from trading_ai.lab.data import LabError, symbols_with_history
from trading_ai.lab.service import LabBusy, LabRequest, last_job, options, start_job
from trading_ai.modes.lab_sleeve import LS_TOOLS, MARKETS, lab_book_id
from trading_ai.modes.requests import lab_mode, request_lab_mode


class LabModeBody(BaseModel):
    market: str = Field(max_length=8)
    mode: str = Field(max_length=8)


def build_lab_router(sf: SessionFactory, ctx: Any) -> APIRouter:
    r = APIRouter(prefix="/lab")

    @r.get("/options")
    async def lab_options() -> dict[str, Any]:
        async with sf() as s:
            have = await symbols_with_history(s)
            books = [b.id for b in (await s.execute(select(Book).order_by(Book.id))).scalars()
                     if not b.id.startswith("lab:")]
        return {**options(), "symbols": have, "books": books}

    @r.post("/run")
    async def lab_run(body: LabRequest, request: Request) -> dict[str, Any]:
        from trading_ai.api.v2 import guard_mutation  # here: v2 imports this module

        guard_mutation(request)
        try:
            return await start_job(sf, body, ctx.limits, getattr(ctx, "fees", None))
        except LabBusy as e:
            raise HTTPException(409, str(e)) from None
        except LabError as e:
            raise HTTPException(422, str(e)) from None

    @r.get("/findings")
    async def lab_findings(limit: int = 50) -> dict[str, Any]:
        """The automatic research: findings on their way through the gate (newest first) and recent scheduled
        runs. Read-only; written by the research service."""
        limit = max(1, min(limit, 200))
        async with sf() as s:
            fs = (await s.execute(select(LabFinding).order_by(LabFinding.id.desc()).limit(limit))).scalars().all()
            ts = (await s.execute(select(LabTrial).order_by(LabTrial.id.desc()).limit(limit))).scalars().all()
            trading = await _trading(s)
            pairs = {f.id: await _pairs_view(s, f, ctx) for f in fs if f.tool in LS_TOOLS}
        return {
            "trading": trading,
            "findings": [{"id": f.id, "family": f.family, "tool": f.tool, "market": f.market, "symbols": f.symbols,
                          "params": f.params, "state": f.state, "t0": f.t0, "checks": f.checks,
                          "sleeve_mult": f.sleeve_mult, "live": f.live, "reason": f.reason,
                          "created_at": f.created_at, "confirmed_at": f.confirmed_at, "ended_at": f.ended_at,
                          **(pairs.get(f.id) or {})}
                         for f in fs],
            "runs": [{"id": t.id, "family": t.family, "tool": t.tool, "market": t.market, "symbols": t.symbols,
                      "label": t.label, "robust_via": t.robust_via, "dsr": t.dsr, "holdout_sharpe": t.holdout_sharpe,
                      "last_bar_ts": t.last_bar_ts, "bars": t.bars, "finding_id": t.finding_id,
                      "gate": (t.summary or {}).get("gate"), "created_at": t.created_at} for t in ts],
        }

    @r.post("/mode")
    async def lab_set_mode(body: LabModeBody, request: Request) -> dict[str, Any]:
        """Paper trading of confirmed findings in a market: auto (default) or off."""
        from trading_ai.api.v2 import guard_mutation

        guard_mutation(request)
        async with sf() as s:
            try:
                row = await request_lab_mode(s, body.market, body.mode, "user")
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
            await s.commit()
            return {"market": row.market, "mode": row.mode, "requested_at": row.requested_at}

    @r.get("/job")
    async def lab_job() -> dict[str, Any]:
        """The running or last finished job, with its result once done."""
        return {"job": last_job()}

    return r


async def _trading(s: Any) -> dict[str, Any]:
    """Per market: whether Lab findings may trade, and what the lab book holds (and which finding owns it)."""
    out: dict[str, Any] = {}
    for m in MARKETS:
        book = await s.get(Book, lab_book_id(m))
        owners = {p.symbol: p.finding_id for p in (await s.execute(
            select(LabPosition).where(LabPosition.book_id == lab_book_id(m)))).scalars()}
        held = [{"symbol": p.symbol, "qty": p.qty, "avg_price": p.avg_price, "finding": owners.get(p.symbol)}
                for p in (await s.execute(select(BookPosition).where(BookPosition.book_id == lab_book_id(m),
                                                                     BookPosition.qty != 0))).scalars()]
        out[m] = {"mode": await lab_mode(s, m), "book": lab_book_id(m) if book else None,
                  "status": book.status if book else None, "cash": book.cash if book else 0.0,
                  "net_contributed": book.net_contributed if book else 0.0, "positions": held}
    return out


def _name(symbol: str) -> str:
    return symbol.split("/")[0].split(":")[-1]


def _money(v: float) -> str:
    return f"${v:,.2f}"


async def _pairs_view(s: Any, f: LabFinding, ctx: Any) -> dict[str, Any]:
    """A pairs finding in plain words, built here so the page never composes trading logic: one entry per frozen
    pair (held or waiting) and a summary. Paper trading only."""
    limits = getattr(ctx, "limits", None)
    lab_short_on = bool(limits and limits.market(f.market).lab_short.enabled)
    params = f.params or {}
    entry_z, exit_z = params.get("entry_z"), params.get("exit_z")
    stop_pct = getattr(limits, "stop_loss_pct", 0.05) if limits else 0.05
    book = lab_book_id(f.market)
    owners = {p.symbol: p.finding_id for p in (await s.execute(
        select(LabPosition).where(LabPosition.book_id == book))).scalars()}
    held = {p.symbol: p for p in (await s.execute(select(BookPosition).where(
        BookPosition.book_id == book, BookPosition.qty != 0))).scalars() if owners.get(p.symbol) == f.id}
    borrow = float(await s.scalar(select(func.coalesce(func.sum(BorrowCharge.amount), 0.0)).where(
        BorrowCharge.finding_id == f.id)) or 0.0)
    dropped = set((f.live or {}).get("dropped") or [])
    out: list[dict[str, Any]] = []
    for pd in f.pairs or []:
        a, b, beta = str(pd["a"]), str(pd["b"]), float(pd["beta"])
        legs = {sym: held[sym] for sym in (a, b) if sym in held}
        item: dict[str, Any] = {"a": a, "b": b, "hedge_ratio": round(beta, 3),
                                "half_life_days": round(float(pd.get("half_life") or 0.0), 1)}
        if legs:
            long_sym = next((sym for sym, p in legs.items() if p.qty > 0), None)
            short_sym = next((sym for sym, p in legs.items() if p.qty < 0), None)
            item["status"] = "open"
            if long_sym and short_sym:
                lm, sm = legs[long_sym].qty * legs[long_sym].avg_price, -legs[short_sym].qty * legs[short_sym].avg_price
                ln, sn = _name(long_sym), _name(short_sym)
                item["headline"] = (f"Long {ln} / short {sn}: a bet that {ln} does better than {sn}, whichever way "
                                    "the market goes.")
                split = ("Equal money on each side" if round(beta, 2) == 1.0
                         else f"{_money(lm)} of {ln} bought against {_money(sm)} of {sn} sold short "
                              f"(hedge ratio {beta:.2f})")
                item["money"] = f"{split}, so a move in the whole market mostly cancels out. Paper money only."
            else:
                item["headline"] = "One side is left: the ledger is closing it because its partner is closed."
        elif f"{a}|{b}" in dropped:
            item["status"] = "dropped"
            item["headline"] = (f"Dropped: {_name(a)} and {_name(b)} were stopped out twice, so the relationship "
                                "looks broken.")
        else:
            item["status"] = "waiting"
            item["headline"] = (f"Waiting: nothing held in {_name(a)} or {_name(b)}. It trades when the gap between "
                                f"them stretches to {entry_z} times its usual size.")
        item["exit"] = (f"Closes both sides together when the gap is back to normal ({exit_z}), if it widens to 4 "
                        "times its usual size (the relationship looks broken), or if the pair loses "
                        f"{stop_pct:.0%} of the money in it.")
        out.append(item)
    if f.state in ("confirmed", "active") and f.pairs:
        passed = next((v for _, v in sorted((f.checks or {}).items(), key=lambda kv: int(kv[0]))
                       if (v or {}).get("pass")), None)
        evidence = (f"Passed the Lab's checks and {passed['trades']} pair trades on {passed['bars']} days it had "
                    "never seen" if passed else "Passed the Lab's checks on days it had never seen")
        ramp = f"trading on paper with {f.sleeve_mult:.0%} of its slot" if f.state == "active" else "waiting for a slot"
        summary = f"{evidence}. {ramp[0].upper()}{ramp[1:]} until live results hold up."
    elif f.state in ("demoted", "retired", "expired"):
        summary = f.reason or f.state
    elif lab_short_on:
        summary = (f"Paper shorts are on for {f.market} Lab pairs only; this one has not passed the gate yet.")
    else:
        summary = f"Research only: short selling is off for {f.market.upper() if f.market == 'us' else f.market}."
    costs = f"Borrowing the short sides has cost {_money(borrow)} so far." if borrow > 0 else None
    return {"pairs": out, "summary": summary, "costs": costs, "paper": True}

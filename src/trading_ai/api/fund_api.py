"""Read-only fund overview and the owner's fund settings (`/api/v2/fund`).

The numbers come from the same books and snapshots as the rest of the dashboard. Each market stays in its own
currency; the consolidated total is translated for display only (like the Home page).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import desc, select

from trading_ai.api.v2 import ConfigBody, V2Context, _convert, _f, _fx, book_view, guard_mutation
from trading_ai.core.archive import not_archived
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import Book, BookSnapshot, Decision, FundState
from trading_ai.core.timeutil import now_ts
from trading_ai.fund import metrics, policy
from trading_ai.fund.config import FundConfigModel
from trading_ai.markets.catalog import CATALOG
from trading_ai.modes.requests import fund_config, save_fund_config

MARKETS = ("crypto", "us", "in")
FUND_KINDS = ("fund_rebalance", "fund_brake")
SHORT_HISTORY_DAYS = 90


def _series(rows: list[tuple[str, float, float, float]], ids: list[str]) -> list[tuple[int, float, float]]:
    per: dict[str, list[tuple[float, float, float]]] = {b: [] for b in ids}
    for bid, ts, eq, c in rows:
        if bid in per:
            per[bid].append((ts, eq, c))
    return metrics.combine([metrics.daily_points(per[b]) for b in ids])


def _decision(d: Decision) -> dict[str, Any]:
    plan = d.plan or {}
    return {"id": d.id, "market": d.book_id.partition(":")[2], "kind": d.kind, "status": d.status,
            "action": d.action, "text": (d.final or {}).get("reason_text", ""), "at": d.decided_at or d.created_at,
            "amount": plan.get("amount"), "currency": plan.get("currency"), "moved": d.status == "executed"
            and d.kind == "fund_rebalance"}


def add_fund_routes(r: APIRouter, sf: SessionFactory, ctx: V2Context) -> None:
    @r.get("/fund")
    async def fund() -> dict[str, Any]:
        now = now_ts()
        rc = ctx.cfg.markets.reporting_currency
        out: dict[str, Any] = {}
        async with sf() as s:
            fx = await _fx(s)
            books = list((await s.execute(select(Book).order_by(Book.id))).scalars())
            snaps = (await s.execute(select(BookSnapshot.book_id, BookSnapshot.ts, BookSnapshot.equity,
                                            BookSnapshot.net_contributed).where(
                BookSnapshot.ts >= now - 400 * metrics.DAY, not_archived(BookSnapshot.book_id)))).all()
            snap_rows = [(b, ts, eq, c) for b, ts, eq, c in snaps]
            feed = list((await s.execute(select(Decision).where(Decision.kind.in_(FUND_KINDS))
                                         .order_by(desc(Decision.id)).limit(30))).scalars())
            total = total_in = 0.0
            partial: list[str] = []
            chart: dict[int, float] = {}
            for m in MARKETS:
                mb = [b for b in books if b.market == m]
                if not mb:
                    continue
                views = {b.id: await book_view(s, ctx, b, now) for b in mb}
                cur = CATALOG[m].currency
                nav = sum(v["equity"] for v in views.values())
                put_in = sum(v["net_contributed"] for v in views.values())
                vals = [p["value"] for v in views.values() for p in v["positions"]]
                gross, net = sum(abs(x) for x in vals), sum(vals)
                inv = views.get(f"investing:{m}")
                trd_eq = sum(v["equity"] for k, v in views.items() if not k.startswith("investing:"))
                lab_eq = sum(v["equity"] for k, v in views.items() if k.startswith("lab:"))
                fs = await s.get(FundState, m)
                cfg = await fund_config(s, m)
                ids = list(views)
                series = _series(snap_rows, ids)
                r_all = metrics.returns(series)
                periods = metrics.ANNUAL_DAYS[m]
                # the split target, as the ledger computes it (risk/fund_ledger.py)
                target = None
                if inv is not None and trd_eq > 0 and fs is not None and fs.prior_trading_weight is not None:
                    r_inv = metrics.returns(_series(snap_rows, [inv["id"]]))
                    r_trd = metrics.returns(_series(snap_rows, [k for k in ids if not k.startswith("investing:")]))
                    target = policy.target_weight(
                        fs.prior_trading_weight, metrics.sharpe(r_trd, periods, policy.MIN_DAYS),
                        metrics.sharpe(r_inv, periods, policy.MIN_DAYS), min(len(r_inv), len(r_trd)), cfg)
                sleeves = []
                if inv is not None:
                    sleeves.append({"key": "investing", "label": "Long-term investing", "equity": inv["equity"],
                                    "weight": inv["equity"] / nav if nav > 0 else 0.0,
                                    "target": (1 - target) if target is not None else None})
                if trd_eq or f"trading:{m}" in views:
                    sleeves.append({"key": "trading", "label": "Short-term trading", "equity": trd_eq,
                                    "lab_equity": lab_eq, "weight": trd_eq / nav if nav > 0 else 0.0,
                                    "target": target})
                for sl in sleeves:
                    sl["gap"] = (sl["weight"] - sl["target"]) if sl["target"] is not None else None
                peak = fs.peak_nav if fs is not None and fs.peak_nav > 0 else nav
                n = len(r_all)
                sh = metrics.sharpe(r_all, periods)
                out[m] = {
                    "label": CATALOG[m].label, "currency": cur, "nav": nav, "net_contributed": put_in,
                    "pnl": nav - put_in, "share": None, "sleeves": sleeves,
                    "gross": gross / nav if nav > 0 else 0.0, "net": net / nav if nav > 0 else 0.0,
                    "cash": sum(v["cash"] for v in views.values()) / nav if nav > 0 else 0.0,
                    "drawdown": _f(max(0.0, 1 - nav / peak)) if peak > 0 else 0.0, "peak_nav": peak,
                    "risk_mult": fs.risk_mult if fs else 1.0, "brake_level": fs.brake_level if fs else 0,
                    "brake_changed_at": fs.brake_changed_at if fs else None,
                    "brake_thresholds": [th for th, _ in policy.BRAKE_LADDER],
                    "brake_ladder": [{"at": th, "mult": mu} for th, mu in policy.BRAKE_LADDER],
                    "returns": {"d7": _f(metrics.period_return(r_all, 7)), "d30": _f(metrics.period_return(r_all, 30)),
                                "d90": _f(metrics.period_return(r_all, 90))},
                    "vol_annual": _f(metrics.vol_annual(r_all, periods)),
                    "sharpe": _f(sh), "history_days": n, "sharpe_min_days": metrics.SHARPE_MIN_DAYS,
                    "history_note": (f"Only {n} days of history. These numbers will swing a lot until there are "
                                     f"about {SHORT_HISTORY_DAYS} days.") if n < SHORT_HISTORY_DAYS else None,
                    "config": cfg.model_dump(), "split_band": cfg.drift_band,
                    "trading_allowed": ctx.limits.market(m).trading_allowed or m == "crypto",
                    "series": [{"day": d * metrics.DAY, "nav": eq} for d, eq, _ in series][-180:],
                }
                conv, conv_in = _convert(nav, cur, rc, fx), _convert(put_in, cur, rc, fx)
                if conv is None or conv_in is None:
                    partial.append(m)
                    continue
                total += conv
                total_in += conv_in
                for d, eq, _ in series[-180:]:
                    chart[d] = chart.get(d, 0.0) + (_convert(eq, cur, rc, fx) or 0.0)
        for v in out.values():
            c = _convert(v["nav"], v["currency"], rc, fx)
            v["share"] = c / total if c is not None and total > 0 else None
        return {
            "now": now, "mode": "paper", "markets": out,
            "consolidated": {"currency": rc, "nav": total, "net_contributed": total_in, "pnl": total - total_in,
                             "partial": partial, "fx": fx, "note": "display only: each market keeps its own currency",
                             "series": [{"day": d * metrics.DAY, "nav": v} for d, v in sorted(chart.items())]},
            "decisions": [_decision(d) for d in feed],
        }

    @r.post("/fund/{market}/config")
    async def set_fund_config(market: str, body: ConfigBody, request: Request) -> dict[str, Any]:
        guard_mutation(request)
        if market not in MARKETS:
            raise HTTPException(404, "unknown market")
        try:
            cfg = FundConfigModel.model_validate(body.config)
        except ValidationError as e:
            raise HTTPException(422, "; ".join(err["msg"] for err in e.errors())[:500]) from e
        async with sf() as s:
            row = await save_fund_config(s, market, cfg, "user", body.note)
            await s.commit()
        return {"ok": True, "version": row.version}

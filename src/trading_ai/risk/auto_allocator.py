"""Keeps automatic books' asset lists current (runs inside the risk process).

For a book whose settings say `allocation: auto` (investing) or `symbols_mode: auto` (trading),
this picks the assets/symbols from market data (modes.auto) when the book has none yet and then
on its refresh schedule. Eligibility is the real hard-limit check (RiskLimits.is_eligible) and the
result must pass the same ceilings as a user's settings. A change is saved as a new settings
version (created_by "auto"), and every run is recorded as an `auto_select` decision so the
dashboard can show why the mix changed. No AI, no network, no orders: purchases and rebalances
then follow the new targets as usual.

Smart-money tips (US) tilt the scores by at most `tip_weight`. When the set of strong tips changes,
an automatic book re-picks early, but at most every `repick_days` (once right away after the upgrade
that introduced tips, when the last selection predates them).
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from trading_ai.core.db import SessionFactory, insert_ignore
from trading_ai.core.models import Book, BookPosition, Decision, ModeConfig, Quote
from trading_ai.core.ops import report_incident
from trading_ai.core.timeutil import now_ts
from trading_ai.markets.catalog import CATALOG
from trading_ai.modes import auto
from trading_ai.modes.config import InvestingConfig, TradingConfig, check_ceilings, parse_config
from trading_ai.modes.requests import save_config
from trading_ai.risk.limits import RiskLimits, ceilings_for

log = logging.getLogger(__name__)
SERVICE = "risk"


class AutoAllocator:
    def __init__(self, sf: SessionFactory, limits: RiskLimits, *, every_s: float = 300.0,
                 clock: Any = now_ts, tip_weight: float = 0.0, repick_days: float = 7.0) -> None:
        self.sf = sf
        self.limits = limits
        self.every_s = every_s
        self.clock = clock
        self.tip_weight = tip_weight
        self.repick_days = repick_days
        self._last_run = 0.0

    async def maybe_step(self) -> dict[str, Any] | None:
        now = self.clock()
        if now - self._last_run < self.every_s:
            return None
        self._last_run = now
        return await self.step()

    async def step(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        async with self.sf() as s:
            books = list((await s.execute(select(Book).where(Book.status != "disabled"))).scalars())
        for book in books:
            try:
                res = await self._book(book)
            except Exception as e:  # one book's bad data must not stop the others or the ledger
                log.exception("auto selection failed for %s", book.id)
                await report_incident(self.sf, SERVICE, "warning", "auto_select_error", f"{book.id}: {e}"[:2000])
                res = "error"
            if res:
                out[book.id] = res
        return out

    @staticmethod
    async def _unbuyable(s: Any, cfg: InvestingConfig, held: set[str], budget: float, market: str) -> bool:
        if CATALOG[market].fractional or budget <= 0:
            return False
        for a in cfg.assets:
            if a.symbol in held:
                continue
            q = await s.get(Quote, a.symbol)
            if q is not None and q.last > a.weight * budget:
                return True
        return False

    async def _book(self, book: Book) -> str | None:
        now = self.clock()
        async with self.sf() as s:
            row = (await s.execute(select(ModeConfig).where(ModeConfig.book_id == book.id)
                                   .order_by(ModeConfig.version.desc()).limit(1))).scalars().first()
            if row is None:
                return None
            cfg = parse_config(row.config)
            is_auto = (isinstance(cfg, InvestingConfig) and cfg.allocation == "auto") or (
                isinstance(cfg, TradingConfig) and cfg.symbols_mode == "auto")
            if not is_auto:
                return None
            empty = not (cfg.assets if isinstance(cfg, InvestingConfig) else cfg.symbols)
            last_dec = (await s.execute(select(Decision).where(
                Decision.book_id == book.id, Decision.kind == "auto_select")
                .order_by(Decision.created_at.desc()).limit(1))).scalars().first()
            last = last_dec.created_at if last_dec is not None else None
            market = book.market

            def eligible(c: auto.Candidate) -> bool:
                return self.limits.is_eligible(c.symbol, market, {
                    "daily_value": c.daily_value, "price": c.price or 0.0,
                    **({"spread_pct": c.spread_pct} if c.spread_pct is not None else {})})[0]

            tips: list[str] = []
            if self.tip_weight > 0:  # strong tips among what this book could pick (cheap: no history read)
                pool = await auto.load_candidates(s, market, with_vol_top=0, tip_weight=1.0, now=now)
                tips = auto.tip_tags(auto.rank(pool, market, eligible))
            positions = list((await s.execute(select(BookPosition).where(
                BookPosition.book_id == book.id, BookPosition.qty > 0))).scalars())
            budget = None
            if isinstance(cfg, InvestingConfig):
                budget = (book.cash + sum(p.qty * p.avg_price for p in positions)) * (1.0 - cfg.cash_reserve_pct)
            fresh = last is not None and now - last < auto.REFRESH_DAYS[cfg.auto.refresh] * 86400
            # A target that can never be bought (one share costs more than its slice) is re-picked
            # early, at most once a day, instead of leaving that money idle until the next refresh.
            stuck = (isinstance(cfg, InvestingConfig) and budget is not None and last is not None
                     and now - last >= 86400
                     and await self._unbuyable(s, cfg, {p.symbol for p in positions}, budget, book.market))
            # New strong tips (or old ones gone): re-pick early, at most every repick_days.
            prev_tips = (last_dec.trigger or {}).get("tips") if last_dec is not None else None
            tipped = (last is not None and self.tip_weight > 0 and list(prev_tips or []) != tips
                      and now - last >= (self.repick_days * 86400 if prev_tips is not None else 0))
            if not empty and fresh and not stuck and not tipped:
                return None
            cands = await auto.load_candidates(s, market, tip_weight=self.tip_weight, now=now)
            ranked = auto.rank(cands, market, eligible)
            held = {p.symbol for p in positions}
            if isinstance(cfg, InvestingConfig):
                prop = auto.propose_investing(cfg, market, ranked, held, self.limits.investing.max_asset_weight,
                                              budget=budget)
                changed = prop is not None and auto.investing_changed(cfg, prop)
                new: InvestingConfig | TradingConfig | None = auto.apply_investing(cfg, prop) if changed and prop else None
                old_view: Any = {a.symbol: a.weight for a in cfg.assets}
            else:
                prop = auto.propose_trading(cfg, market, ranked, held)
                changed = prop is not None and set(prop.symbols) != set(cfg.symbols)
                new = auto.apply_trading(cfg, prop) if changed and prop else None
                old_view = list(cfg.symbols)
            if prop is None:
                return "waiting for market data" if empty else None
            version: int | None = None
            if new is not None:
                errs = check_ceilings(new, ceilings_for(self.limits, book.mode, market))
                if errs:
                    await report_incident(self.sf, SERVICE, "warning", "auto_select_rejected",
                                          f"{book.id}: {'; '.join(errs)}"[:2000])
                    return "rejected by hard limits"
                version = (await save_config(s, book.id, new, "auto",
                                             note="automatic selection from market data")).version
            rationale = " ; ".join(prop.explanation) if changed else (
                "automatic selection checked: the current list is still the best fit; nothing changed")
            await insert_ignore(s, Decision, {
                "event_key": f"auto:{book.id}:{int(now)}", "book_id": book.id, "symbol": None,
                "kind": "auto_select", "trigger": {"refresh": cfg.auto.refresh, "eligible": len(ranked),
                                                   "tips": tips, **({"reason": "tips changed"} if tipped else {})},
                "status": "decided", "action": "update" if changed else "hold",
                "plan": {"before": old_view, **prop.as_dict(), "settings_version": version},
                "final": {"rationale": rationale}, "created_at": now, "decided_at": now, "cost_usd": 0.0,
            }, ["event_key"])
            await s.commit()
        log.info("auto selection %s: %s", book.id, rationale)
        return "updated" if changed else "checked"

"""Pipeline cycle: SCOUT, CHART, NEWS, STRATEGIST, COST, RISK, SKEPTIC, and the journal. SHADOW MODE ONLY.

Trade opening is disabled. A cycle never writes the live database: its only outputs are rows in the pipeline database.
A plan that every gate approves is recorded as shadow_would_open, and nothing else happens.

Every rejection is journaled with a stage and a reason, so the reasons that block most opportunities can be counted.
Each symbol runs inside its own try block: one bad symbol is journaled as an error and the cycle continues.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import numpy as np

from trading_ai.pipeline import ai_stages, costs, gdelt_client, risk_bridge, skeptic, strategist
from trading_ai.pipeline import risk_manager as rm
from trading_ai.pipeline.news import STALE_AFTER_S
from trading_ai.pipeline.scout_chart import Setup, chart, scout
from trading_ai.pipeline.universe import Member, may_open_new_entry
from trading_ai.strategies.base import Candles
from trading_ai.strategies.indicators import rsi

ALLOWED_MODES = ("shadow",)
SHADOW_WOULD_OPEN = "shadow_would_open"
SECONDS_PER_DAY = 86400


class LiveModeRefused(RuntimeError):
    """Raised for any mode other than shadow. There is no code path that opens a trade."""


def require_shadow(mode: str) -> None:
    if mode not in ALLOWED_MODES:
        raise LiveModeRefused(f"mode {mode!r} is refused: only shadow mode exists in this build")


class CandleSource(Protocol):
    def candles(self, symbol: str) -> Candles | None: ...


class BookSource(Protocol):
    def book(self, symbol: str) -> tuple[list[list[float]], list[list[float]]] | None: ...


class Reviewer(Protocol):
    async def complete(self, system: str, user: str) -> str: ...


@dataclass
class CycleSummary:
    outcomes: dict[str, int] = field(default_factory=dict)

    def count(self, outcome: str) -> None:
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1


def _journal(pipe: sqlite3.Connection, ts: float, symbol: str, outcome: str, payload: dict[str, object]) -> None:
    pipe.execute(
        "INSERT INTO decision_journal (ts, symbol, outcome, payload) VALUES (?, ?, ?, ?)",
        (ts, symbol, outcome, json.dumps(payload, allow_nan=False, sort_keys=True, default=str)),
    )


def _volume_ratio(c: Candles) -> float:
    avg = float(np.mean(c.volume[-21:-1]))
    return float(c.volume[-1]) / avg if avg > 0 else 0.0


def _alt_catalyst(pipe: sqlite3.Connection, sym: str, now: float, demoted: set[str]) -> tuple[bool, str]:
    """A breakout needs a fresh, non-delayed, coin-matched article that the NEWS triage did not demote.
    Syndicated copies (same normalised title) count once; two independent outlets make it 'confirmed'."""
    from trading_ai.pipeline import news_sources
    from trading_ai.pipeline.news import normalise_title

    items = [i for i in news_sources.fresh_catalyst_items(pipe, sym, now) if i.url not in demoted]
    if not items:
        return False, "no fresh coin-matched article"
    first_by_title: dict[str, str] = {}
    for item in sorted(items, key=lambda i: i.seen_utc):
        first_by_title.setdefault(normalise_title(item.title), item.domain)
    outlets = set(first_by_title.values())
    return True, "confirmed" if len(outlets) >= 2 else "reported"


def _fresh_catalyst(pipe: sqlite3.Connection, sym: str, now: float, news_ok: bool, gdelt_enabled: bool,
                    demoted: set[str]) -> bool:
    """True only with a fresh, source-verified, coin-matched catalyst. Delayed news (NewsData.io) never counts.
    A valid fresh GDELT result may count when GDELT is enabled; a GDELT failure only means news is unavailable."""
    if not news_ok:
        return False
    if gdelt_enabled:
        return gdelt_client.breakout_gate_items(pipe, sym, now, demoted)[0]
    return _alt_catalyst(pipe, sym, now, demoted)[0]


def _shadow_entries_today(pipe: sqlite3.Connection, now: float) -> int:
    day_start = now - (now % SECONDS_PER_DAY)
    return int(pipe.execute(
        "SELECT COUNT(*) FROM decision_journal WHERE outcome = ? AND ts >= ?", (SHADOW_WOULD_OPEN, day_start)
    ).fetchone()[0])


async def cycle(
    pipe: sqlite3.Connection,
    *,
    mode: str,
    live_db_path: str,
    members: list[Member],
    candles: CandleSource,
    books: BookSource,
    news_http: httpx.AsyncClient,
    prices: Mapping[str, float],
    caps: rm.Caps,
    allowed_symbols: tuple[str, ...] = (),
    taker_fee: float,
    reviewer: Reviewer | None = None,
    llm: Any = None,
    ai_gate: Callable[[str], bool] | None = None,
    gdelt_enabled: bool = False,
    alt_news_ok: bool = False,
    now: Callable[[], float] = time.time,
) -> CycleSummary:
    require_shadow(mode)
    summary = CycleSummary()
    stamp = now()

    # News availability. GDELT is OFF unless explicitly enabled (it refused every request in testing). Without it,
    # news is available only when an alternative source succeeded this cycle (alt_news_ok). Outages never gate a setup
    # negatively: they are journaled as unavailable.
    if gdelt_enabled:
        news = await gdelt_client.fetch_headlines(pipe, news_http, now=now)
        news_ok, news_reason = news.ok, news.reason
        if not news.ok:
            _journal(pipe, stamp, "*", "news_request_failed", {"source": "gdelt", "reason": news.reason})
    else:
        news_ok = alt_news_ok
        news_reason = "no news source succeeded this cycle" if not alt_news_ok else "ok"
        if not alt_news_ok:
            _journal(pipe, stamp, "*", "news_unavailable", {"reason": news_reason})

    # Recorded every cycle so the dashboard and weekly summary can show when fresh news is unavailable.
    _journal(pipe, stamp, "*", "fresh_news_state", {"available": bool(news_ok), "reason": news_reason})

    # NEWS triage (AI, optional): the model may demote a headline; it cannot create a coin match or approve a trade.
    demoted: set[str] = set()
    if llm is not None and news_ok:
        fresh: list[tuple[str, str, str | None]]
        if gdelt_enabled:
            fresh = [(i.url, i.title, i.coin) for i in gdelt_client.load_recent(pipe, stamp - STALE_AFTER_S) if i.coin]
        else:
            from trading_ai.pipeline import news_sources

            fresh = [(i.url, i.title, i.coin) for i in news_sources.fresh_items_any_coin(pipe, stamp)]
        if fresh and ai_gate is not None and not ai_gate("triage"):
            # Daily triage ceiling reached: no labels, so nothing is demoted. The model can only demote; skipping it
            # never creates a catalyst.
            _journal(pipe, stamp, "*", "news_triage", {"skipped": "daily triage ceiling reached"})
        else:
            labels = await ai_stages.triage_headlines(llm, [(u, t) for u, t, _ in fresh])
            coin_of = {u: c for u, _, c in fresh}
            demoted = {u for u, asset in labels.items() if asset == "none" or asset != coin_of.get(u)}
            _journal(pipe, stamp, "*", "news_triage", {"labelled": len(labels), "demoted": len(demoted)})

    for member in members:
        sym = member.pair
        try:
            if allowed_symbols and sym not in allowed_symbols:
                _journal(pipe, stamp, sym, "rejected", {"stage": "universe", "reason": "not in shadow allow-list"})
                summary.count("rejected")
                continue
            allowed, why = may_open_new_entry(member)
            if not allowed:
                _journal(pipe, stamp, sym, "skipped", {"stage": "universe", "reason": why})
                summary.count("skipped")
                continue
            c = candles.candles(sym)
            if c is None:
                _journal(pipe, stamp, sym, "rejected", {"stage": "data", "reason": "no candles"})
                summary.count("rejected")
                continue
            scouted = scout(sym, c)
            if isinstance(scouted, str):
                _journal(pipe, stamp, sym, "rejected", {"stage": "scout", "reason": scouted})
                summary.count("rejected")
                continue
            found = chart(sym, c)
            if isinstance(found, str):
                _journal(pipe, stamp, sym, "no_setup", {"stage": "chart", "reason": found})
                summary.count("no_setup")
                continue
            setup: Setup = found

            level = "not_checked"
            if setup.name == "volume_breakout":
                if not news_ok:
                    gate_ok, level = False, news_reason
                elif gdelt_enabled:
                    gate_ok, level = gdelt_client.breakout_gate_items(pipe, sym, stamp, demoted)
                else:
                    gate_ok, level = _alt_catalyst(pipe, sym, stamp, demoted)
                if not gate_ok:
                    # News being unavailable is NOT evidence against the setup: it is journaled separately.
                    outcome = "rejected" if news_ok else "unavailable"
                    _journal(pipe, stamp, sym, outcome, {"stage": "news", "reason": level})
                    summary.count(outcome)
                    continue

            if llm is not None:
                # STRATEGIST (AI): the model may choose only among detected setups. No valid choice means no trade.
                if ai_gate is not None and not ai_gate("review"):
                    _journal(pipe, stamp, sym, "unavailable",
                             {"stage": "strategist", "reason": "daily STRATEGIST ceiling reached"})
                    summary.count("unavailable")
                    continue
                name, status = await ai_stages.choose_setup_detail(llm, [setup.name])
                if name is None:
                    # An unavailable model is an outage, not evidence against the setup. Either way: no trade.
                    outcome = "unavailable" if status == "unavailable" else "rejected"
                    _journal(pipe, stamp, sym, outcome, {"stage": "strategist", "reason": f"model choice {status}"})
                    summary.count(outcome)
                    continue
            else:
                name = strategist.choose([setup.name])
            book = books.book(sym)
            if book is None:
                _journal(pipe, stamp, sym, "rejected", {"stage": "cost", "reason": "no order book"})
                summary.count("rejected")
                continue
            est = costs.estimate(
                entry=setup.reference_price, bids=book[0], asks=book[1],
                order_notional=caps.max_order_notional, taker_fee=taker_fee,
            )
            if isinstance(est, str):
                _journal(pipe, stamp, sym, "rejected", {"stage": "cost", "reason": est})
                summary.count("rejected")
                continue

            cur = pipe.execute(
                "INSERT INTO candidates (ts, symbol, setup, tier, reference_price, atr, news_level, status, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'detected', ?)",
                (stamp, sym, setup.name, member.tier, setup.reference_price, setup.atr, level, setup.detail),
            )
            candidate_id = cur.lastrowid
            if candidate_id is None:
                raise RuntimeError("candidate insert returned no row id")

            proposal, why = strategist.propose(setup.reference_price, setup.atr, name or "", est.per_unit)
            if proposal is None:
                _journal(pipe, stamp, sym, "rejected", {"stage": "strategist", "reason": why})
                summary.count("rejected")
                continue

            portfolio = risk_bridge.read_portfolio(live_db_path, prices, now=now)
            portfolio = risk_bridge.with_extra_entries(portfolio, _shadow_entries_today(pipe, stamp))
            verdict = risk_bridge.decide(
                pipe,
                candidate_id=int(candidate_id),
                symbol=sym,
                proposal=proposal,
                portfolio=portfolio,
                caps=caps,
                depth_usd_top10=sum(p * q for p, q in book[1][:10]),
                now=stamp,
            )
            if not verdict.decision.approved:
                _journal(pipe, stamp, sym, "rejected", {
                    "stage": "risk", "binding": verdict.decision.binding,
                    "reason": "; ".join(verdict.decision.reasons) or verdict.decision.binding,
                })
                summary.count("rejected")
                continue

            if setup.name != "volume_breakout" and not _fresh_catalyst(pipe, sym, stamp, news_ok, gdelt_enabled,
                                                                       demoted):
                # Pullback and mean reversion: without a fresh, source-verified catalyst the review is INCOMPLETE.
                # The plan is recorded as a hypothetical so its outcome can be tracked separately. It is never an
                # approval and can never open a simulated trade.
                _journal(pipe, stamp, sym, "hypothetical", {
                    "stage": "news", "reason": "review incomplete: no fresh catalyst", "setup": setup.name,
                    "plan_id": verdict.plan_id, "entry": proposal.entry,
                    "stop": proposal.entry - proposal.stop_atr_multiple * proposal.atr,
                    "target": proposal.entry + proposal.target_r * proposal.stop_atr_multiple * proposal.atr,
                    "horizon_hours": proposal.horizon_hours, "notional": verdict.decision.notional,
                })
                summary.count("hypothetical")
                continue

            headlines = tuple(
                (i.title, i.domain, time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(i.seen_utc)))
                for i in gdelt_client.load_recent(pipe, stamp - STALE_AFTER_S)
                if i.coin == sym
            )
            ev = skeptic.Evidence(
                symbol=sym,
                setup=setup.name,
                last_close=float(c.close[-1]),
                atr=setup.atr,
                volume_ratio=_volume_ratio(c),
                rsi=float(rsi(c.close, 14)[-1]),
                entry=proposal.entry,
                stop=proposal.entry - proposal.stop_atr_multiple * proposal.atr,
                target=proposal.entry + proposal.target_r * proposal.stop_atr_multiple * proposal.atr,
                horizon_hours=proposal.horizon_hours,
                notional=verdict.decision.notional,
                headlines=headlines,
                news_level=level,
            )
            if reviewer is None:
                # No Gemini key: the review is incomplete. It is recorded as such and never counted as approval.
                review = skeptic.SkepticResult("needs_data", "incomplete: no SKEPTIC model configured", "unavailable")
                summary.count("review_incomplete")
            else:
                review = await skeptic.review(reviewer, ev)
            pipe.execute(
                "INSERT INTO verdicts (ts, plan_id, gate, approved, notional, binding, reason) "
                "VALUES (?, ?, 'skeptic', ?, 0, ?, ?)",
                (stamp, verdict.plan_id, 1 if review.verdict == "approve" else 0, review.source, review.reason[:300]),
            )
            ok, gate_why = skeptic.final_gate(verdict.decision.approved, review)
            if ok:
                # The only outcome an approved plan can have in this build. No order, no live write.
                _journal(pipe, stamp, sym, SHADOW_WOULD_OPEN, {
                    "setup": setup.name, "notional": verdict.decision.notional, "plan_id": verdict.plan_id,
                    "cost_per_unit": est.per_unit, "provisional_rules": strategist.PROVISIONAL,
                })
                summary.count(SHADOW_WOULD_OPEN)
            else:
                _journal(pipe, stamp, sym, "rejected", {"stage": "skeptic", "reason": gate_why,
                                                        "review_source": review.source})
                summary.count("rejected")
        except Exception as exc:  # one symbol must never stop the cycle
            _journal(pipe, stamp, sym, "error", {"stage": "cycle", "error": type(exc).__name__})
            summary.count("error")
    return summary

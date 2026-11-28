"""Smart-money data service: politicians' trades and institutions' 13F holdings -> per-symbol tips.

Read-only. Fetches public disclosures and writes only its own tables (disclosure_reports,
politician_trades, institution_filings, institution_holdings, smart_signals), incidents and its
heartbeat ("smartmoney"). It never places, sizes or simulates orders: automatic US picks read the
signal (modes.auto) as one nudge among others, and the hard limits still decide what may be bought.

Signal per symbol, from disclosures made public in the last `signal_window_days`:
  politicians:  B members net buying (stock/ETF purchases, call options bought) vs S net selling
                (sales, put options bought); score (B - S) / (B + S + 2)
  institutions: weighted count of tracked institutions that opened or grew a position by >= 10% in
                their latest 13F vs the one before (A) and that cut it by >= 10% or sold out (C);
                score (A - C) / (A + C + 2)
  combined:     the mean of the parts that have data, in [-1, 1]. The "+ 2" shrinks thin evidence
                towards 0: one member buying gives 0.33, not 1.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select

from trading_ai.core.config import AppConfig, SmartMoneyConfig
from trading_ai.core.db import SessionFactory, insert_ignore, upsert
from trading_ai.core.models import (
    DisclosureReport,
    InstitutionFiling,
    InstitutionHolding,
    PoliticianTrade,
    SmartSignal,
)
from trading_ai.core.ops import beat, report_incident
from trading_ai.core.settings import Settings
from trading_ai.marketdata.house import (
    SIGNAL_ASSET_TYPES,
    HouseClient,
    HouseError,
    HouseFiling,
    parse_ptr_text,
)
from trading_ai.marketdata.sec13f import (
    Filing13F,
    SecClient,
    SecError,
    lookup_ticker,
    valid_user_agent,
)

log = logging.getLogger(__name__)
SERVICE = "smartmoney"
STEP_SECONDS = 120
SIGNAL_EVERY_S = 3600
FAILED_RETRY_S = 6 * 3600
KEEP_PERIODS = 3  # 13F quarters kept per institution
INST_CHANGE = 0.10  # +/-10% shares counts as adding / cutting
INST_STALE_DAYS = 200  # a latest 13F older than this (filer stopped filing) does not count
TOP_POSITIONS = 150  # per filer and quarter, by value: the positions whose changes count
DONE = ("parsed", "no_trades", "unreadable", "missing")
# clean stock-split factors (and reverse splits): a position whose implied price moved by one of these
# between quarters while the share count moved the other way was split, not bought or sold
_SPLITS = (1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0)
_TICKER = re.compile(r"[A-Z][A-Z0-9.]{0,9}")


@dataclass
class FeedStatus:
    status: str = "starting"
    reason: str = ""
    last_success: float | None = None

    def set(self, status: str, reason: str = "") -> None:
        self.status, self.reason = status, reason[:200]

    def info(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "last_success": self.last_success}


def _today(now: float) -> datetime:
    return datetime.fromtimestamp(now, UTC)


def split_factor(prev_price: float, cur_price: float) -> float:
    """k when the implied per-share price fell by a clean split factor k (1/k for a reverse split), else 1."""
    if prev_price <= 0 or cur_price <= 0:
        return 1.0
    pr = prev_price / cur_price
    if 0.7 < pr < 1.4:
        return 1.0
    for k in _SPLITS:
        for f in (k, 1.0 / k):
            if abs(pr / f - 1.0) < 0.08:
                return f
    return 1.0


async def compute_signals(sf: SessionFactory, cfg: SmartMoneyConfig, now: float) -> int:
    """Rebuild smart_signals from stored disclosures. Returns the number of symbols with a signal."""
    cutoff = (_today(now) - timedelta(days=cfg.signal_window_days)).date().isoformat()
    stale = (_today(now) - timedelta(days=INST_STALE_DAYS)).date().isoformat()
    weights = {str(i.cik): (i.weight, i.name) for i in cfg.institutions}
    async with sf() as s:
        trades = list((await s.execute(select(PoliticianTrade).where(
            PoliticianTrade.disclosed_on >= cutoff, PoliticianTrade.asset_type.in_(SIGNAL_ASSET_TYPES),
            PoliticianTrade.action.in_(("buy", "sell"))))).scalars())
        filings = list((await s.execute(select(InstitutionFiling).where(
            InstitutionFiling.status == "stored"))).scalars())
        by_cik: dict[str, list[InstitutionFiling]] = defaultdict(list)
        for f in filings:
            if f.cik in weights:
                by_cik[f.cik].append(f)
        Book13F = dict[str, tuple[float, float]]
        pairs: list[tuple[InstitutionFiling, Book13F, Book13F, set[str]]] = []
        for _cik, fs in by_cik.items():
            fs.sort(key=lambda f: (f.period, f.filed_on), reverse=True)
            if len(fs) < 2 or fs[0].filed_on < stale or fs[0].period == fs[1].period:
                continue
            books: list[dict[str, tuple[float, float]]] = []
            for f in fs[:2]:
                rows_ = (await s.execute(select(InstitutionHolding.symbol, InstitutionHolding.shares,
                                                InstitutionHolding.value_usd).where(
                    InstitutionHolding.accession == f.accession))).all()
                books.append({sym: (float(sh), float(v)) for sym, sh, v in rows_})
            # only positions that matter to the filer (its top holdings by value in either quarter):
            # a bank's thousands of tiny client positions moving is noise, not a view
            top: set[str] = set()
            for b in books:
                top.update(sorted(b, key=lambda k: b[k][1], reverse=True)[:TOP_POSITIONS])
            pairs.append((fs[0], books[0], books[1], top))

    # politicians: each member counts once per symbol, by the sign of their net (minimum) amount
    member_net: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    pol_last: dict[str, str] = {}
    pol_usd: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for t in trades:
        bull = (t.asset_type != "OP" and t.action == "buy") or (t.asset_type == "OP" and t.action == "buy" and t.option == "call")
        bear = (t.asset_type != "OP" and t.action == "sell") or (t.asset_type == "OP" and t.action == "buy" and t.option == "put")
        if not (bull or bear):
            continue
        amt = max(t.amount_min, 1.0)
        member_net[t.symbol][t.member] += amt if bull else -amt
        pol_usd[t.symbol][0 if bull else 1] += amt
        pol_last[t.symbol] = max(pol_last.get(t.symbol, ""), t.disclosed_on)

    inst_add: dict[str, list[str]] = defaultdict(list)
    inst_cut: dict[str, list[str]] = defaultdict(list)
    inst_w: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    inst_last: dict[str, str] = {}
    for latest, cur, prev, top in pairs:
        w, name = weights[latest.cik]
        for sym in sorted(top):
            (c, cv), (p, pv) = cur.get(sym, (0.0, 0.0)), prev.get(sym, (0.0, 0.0))
            if c > 0 and p > 0 and cv > 0 and pv > 0:
                # a split moves the price one way and the share count the other way by the same factor;
                # a price move alone (shares unchanged) is not a split
                k = split_factor(pv / p, cv / c)
                if k != 1.0 and abs(math.log(c / p) - math.log(k)) < abs(math.log(c / p)):
                    p *= k  # compare in today's shares
            if (p <= 0 < c) or (p > 0 and c >= p * (1 + INST_CHANGE)):
                inst_add[sym].append(name)
                inst_w[sym][0] += w
            elif p > 0 and c <= p * (1 - INST_CHANGE):
                inst_cut[sym].append(name)
                inst_w[sym][1] += w
            else:
                continue
            inst_last[sym] = max(inst_last.get(sym, ""), latest.filed_on)

    rows: list[dict[str, Any]] = []
    for sym in set(member_net) | set(inst_w):
        buyers = sorted(m for m, v in member_net.get(sym, {}).items() if v > 0)
        sellers = sorted(m for m, v in member_net.get(sym, {}).items() if v < 0)
        a, c = inst_w.get(sym, [0.0, 0.0])
        parts = []
        if buyers or sellers:
            parts.append((len(buyers) - len(sellers)) / (len(buyers) + len(sellers) + 2))
        if a or c:
            parts.append((a - c) / (a + c + 2))
        if not parts:
            continue
        score = max(-1.0, min(1.0, sum(parts) / len(parts)))
        rows.append({
            "symbol": sym, "market": "us", "score": round(score, 4), "pol_buyers": len(buyers),
            "pol_sellers": len(sellers), "inst_adds": round(a, 3), "inst_cuts": round(c, 3),
            "as_of": max(pol_last.get(sym, ""), inst_last.get(sym, "")) or _today(now).date().isoformat(),
            "updated_at": now,
            "detail": {
                "politicians": {"buyers": buyers[:6], "sellers": sellers[:6],
                                "bought_usd_min": round(pol_usd[sym][0]), "sold_usd_min": round(pol_usd[sym][1]),
                                "last_disclosed": pol_last.get(sym)} if (buyers or sellers) else None,
                "institutions": {"added": sorted(inst_add.get(sym, []))[:8], "cut": sorted(inst_cut.get(sym, []))[:8],
                                 "last_filed": inst_last.get(sym)} if (a or c) else None,
            },
        })
    async with sf() as s:
        await s.execute(delete(SmartSignal))
        for i in range(0, len(rows), 400):
            await upsert(s, SmartSignal, rows[i:i + 400], ["symbol"],
                         ["market", "score", "pol_buyers", "pol_sellers", "inst_adds", "inst_cuts", "detail",
                          "as_of", "updated_at"])
        await s.commit()
    return len(rows)


async def strong_tips(sf: SessionFactory, market: str, limit: int, min_score: float = 0.25) -> list[str]:
    """Symbols with a clearly positive signal backed by more than one source of buying, best first."""
    if limit <= 0:
        return []
    try:
        async with sf() as s:
            rows = list((await s.execute(select(SmartSignal).where(
                SmartSignal.market == market, SmartSignal.score >= min_score)
                .order_by(SmartSignal.score.desc(), SmartSignal.symbol))).scalars())
    except Exception:  # tips are optional: never let them stop a price feed
        log.exception("could not read smart-money tips")
        return []
    rows = [r for r in rows if r.pol_buyers + r.inst_adds >= 2]
    rows.sort(key=lambda r: (-r.score, -(r.pol_buyers + r.inst_adds), r.symbol))
    return [r.symbol for r in rows[:limit]]


class SmartMoneyService:
    def __init__(
        self,
        cfg: AppConfig,
        sf: SessionFactory,
        settings: Settings,
        house: HouseClient | None = None,
        sec: SecClient | None = None,
        clock: Callable[[], float] = time.time,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.cfg = cfg.smart_money
        self.sf = sf
        self.clock = clock
        self._sleep = sleep
        if house is None and self.cfg.enabled and self.cfg.house_enabled:
            house = HouseClient()
        self.house = house
        ua = settings.sec_user_agent
        if sec is None and self.cfg.enabled and self.cfg.sec_enabled and valid_user_agent(ua):
            assert ua is not None
            sec = SecClient(ua)
        self.sec = sec
        self.status = {k: FeedStatus() for k in ("house", "sec", "signals")}
        self._house_queue: list[HouseFiling] = []
        self._house_index_at = -math.inf
        self._sec_at = -math.inf
        self._signals_at = -math.inf
        self._dirty = True
        self._tickers: dict[str, str] | None = None
        self._tickers_at = -math.inf
        self.keepalive_s = 30.0
        self._stepping = False
        self._last_beat: tuple[str, dict[str, Any]] = ("working", {})

    async def close(self) -> None:
        for c in (self.house, self.sec):
            if c is not None:
                await c.close()

    async def step(self) -> dict[str, Any]:
        now = self.clock()
        await self._house_step(now)
        await self._sec_step(now)
        st = self.status["signals"]
        if not self.cfg.enabled:
            st.set("disabled", "smart_money.enabled is false")
        elif self._house_queue:
            # wait for the whole backlog: tips from a tenth of the reports would trigger early re-picks
            st.set("waiting", f"{len(self._house_queue)} politicians' reports still to read")
        elif self._dirty or now - self._signals_at >= SIGNAL_EVERY_S:
            n = await compute_signals(self.sf, self.cfg, now)
            self._dirty, self._signals_at = False, now
            # a score is not yet a tip: picks use it only when two or more sources agree (modes.auto)
            st.set("ok", f"{n} stocks scored from the reports")
            st.last_success = now
        info = {k: v.info() for k, v in self.status.items()}
        overall = "degraded" if any(v.status == "degraded" for v in self.status.values()) else "ok"
        self._last_beat = (overall, info)
        await beat(self.sf, SERVICE, status=overall, info=info)
        return info

    async def run_forever(self) -> None:
        log.info("smart-money service started (public disclosures, read-only)")
        # One keepalive for the whole loop, not just during steps: the 120 s sleep between steps plus
        # a 30 s keepalive delay left the heartbeat ~150 s old, close to the supervisor's 180 s restart.
        keepalive = asyncio.create_task(self._keepalive())
        try:
            while True:
                self._stepping = True
                try:
                    await self.step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # never die on one bad step
                    msg = f"{type(e).__name__}: {e}"[:500]
                    await report_incident(self.sf, SERVICE, "warning", "smartmoney_step_error", msg)
                    self._last_beat = ("degraded", {"error": msg[:200]})
                    await beat(self.sf, SERVICE, status="degraded", info={"error": msg[:200]})
                finally:
                    self._stepping = False
                await self._sleep(STEP_SECONDS)
        finally:
            keepalive.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await keepalive
            await self.close()

    async def _keepalive(self) -> None:
        """Beat every `keepalive_s`: "working" during a step (big 13F downloads take a while), and the
        last step's own status while sleeping between steps."""
        while True:
            await asyncio.sleep(self.keepalive_s)
            if self._stepping:
                await beat(self.sf, SERVICE, status="working", info={k: v.info() for k, v in self.status.items()})
            else:
                status, info = self._last_beat
                await beat(self.sf, SERVICE, status=status, info=info)

    # ------------------------------------------------------------------ House
    async def _house_step(self, now: float) -> None:
        st = self.status["house"]
        if not (self.cfg.enabled and self.cfg.house_enabled) or self.house is None:
            st.set("disabled", "smart_money.house_enabled is false")
            return
        try:
            if not self._house_queue and now - self._house_index_at >= self.cfg.house_refresh_hours * 3600:
                await self._house_refresh(now)
        except HouseError as e:
            self._house_index_at = now - self.cfg.house_refresh_hours * 3600 + 1800  # try again in 30 min
            st.set("degraded", f"House index: {e}")
            return
        batch = self._house_queue[: self.cfg.house_reports_per_step]
        del self._house_queue[: len(batch)]
        for f in batch:
            await self._house_report(f, now)
        async with self.sf() as s:
            reports = (await s.execute(select(DisclosureReport.status).where(DisclosureReport.source == "house"))).scalars()
            counts: dict[str, int] = defaultdict(int)
            for r in reports:
                counts[r] += 1
        waiting = f"; {len(self._house_queue)} waiting" if self._house_queue else ""
        st.set("ok", f"{counts['parsed']} reports with trades, {counts['unreadable']} scanned (unreadable), "
                     f"{counts['failed']} failed{waiting}")
        st.last_success = now

    async def _house_refresh(self, now: float) -> None:
        assert self.house is not None
        today = _today(now).date()
        start = today - timedelta(days=self.cfg.house_lookback_days)
        filings: list[HouseFiling] = []
        for year in range(start.year, today.year + 1):
            filings += await self.house.index(year)
        cutoff = start.isoformat()
        async with self.sf() as s:
            rows = (await s.execute(select(DisclosureReport.report_id, DisclosureReport.status,
                                           DisclosureReport.fetched_at).where(
                DisclosureReport.source == "house"))).all()
        done = {rid for rid, status, at in rows if status in DONE or now - at < FAILED_RETRY_S}
        todo = {f.doc_id: f for f in filings if f.filed_on >= cutoff and f.doc_id not in done}
        self._house_queue = sorted(todo.values(), key=lambda f: (f.filed_on, f.doc_id), reverse=True)  # newest first
        self._house_index_at = now

    async def _house_report(self, f: HouseFiling, now: float) -> None:
        assert self.house is not None
        error = None
        trades = []
        try:
            text = await self.house.report_text(f)
        except HouseError as e:
            text, error = None, str(e)[:200]
        except Exception as e:  # one odd PDF must not stop the others
            text, error = None, f"{type(e).__name__}"[:200]
        if error:
            status = "failed"
        elif text is None:
            status = "missing"
        elif not text.strip():
            status = "unreadable"  # a scanned paper filing: no text to read
        else:
            trades = [t for t in parse_ptr_text(text) if _TICKER.fullmatch(t.ticker)]
            status = "parsed" if trades else "no_trades"
        async with self.sf() as s:
            for t in trades:
                await insert_ignore(s, PoliticianTrade, {
                    "source": "house", "report_id": f.doc_id, "row": t.row, "member": f.member,
                    "symbol": "US:" + t.ticker, "asset_type": t.asset_type, "action": t.action, "option": t.option,
                    "owner": t.owner, "traded_on": t.traded_on, "disclosed_on": f.filed_on,
                    "amount_min": t.amount_min, "amount_max": t.amount_max, "detected_at": now,
                }, ["source", "report_id", "row"])
            await upsert(s, DisclosureReport, [{
                "source": "house", "report_id": f.doc_id, "member": f.member, "district": f.state_district,
                "filed_on": f.filed_on, "status": status, "trades": len(trades), "fetched_at": now, "error": error,
            }], ["source", "report_id"], ["member", "district", "filed_on", "status", "trades", "fetched_at", "error"])
            await s.commit()
        if trades:
            self._dirty = True

    # ------------------------------------------------------------------ SEC 13F
    async def _sec_step(self, now: float) -> None:
        st = self.status["sec"]
        if not (self.cfg.enabled and self.cfg.sec_enabled):
            st.set("disabled", "smart_money.sec_enabled is false")
            return
        if self.sec is None:
            st.set("unavailable", "SEC_USER_AGENT not set: your name and email, entered with deploy\\set-secrets.ps1")
            return
        if now - self._sec_at < self.cfg.sec_refresh_hours * 3600:
            return
        self._sec_at = now
        errors: list[str] = []
        try:
            if self._tickers is None or now - self._tickers_at > 7 * 86400:
                self._tickers = await self.sec.company_tickers()
                self._tickers_at = now
        except SecError as e:
            self._sec_at = now - self.cfg.sec_refresh_hours * 3600 + 3600  # retry in an hour
            st.set("degraded", f"ticker list: {e}")
            return
        async with self.sf() as s:
            stored = set((await s.execute(select(InstitutionFiling.accession).where(
                InstitutionFiling.status == "stored"))).scalars())
        for inst in self.cfg.institutions:
            try:
                _, filings = await self.sec.submissions(str(inst.cik))
            except SecError as e:
                errors.append(f"{inst.name}: {e}")
                continue
            latest: dict[str, Filing13F] = {}
            for f in filings:  # newest first: the original filing per quarter, last two quarters
                if f.period not in latest:
                    latest[f.period] = f
                if len(latest) >= 2:
                    break
            if not latest:
                errors.append(f"{inst.name}: no 13F filings found")
            for f in latest.values():
                if f.accession not in stored:
                    err = await self._store_13f(f, now)
                    if err:
                        errors.append(f"{inst.name}: {err}")
        st.set("degraded" if errors else "ok", "; ".join(errors)[:200])
        if not errors:
            st.last_success = now

    async def _store_13f(self, f: Filing13F, now: float) -> str | None:
        assert self.sec is not None and self._tickers is not None
        try:
            positions = await self.sec.holdings(f)
        except SecError as e:
            async with self.sf() as s:
                await upsert(s, InstitutionFiling, [{
                    "accession": f.accession, "cik": f.cik, "filer": f.filer, "period": f.period,
                    "filed_on": f.filed_on, "status": "failed", "positions": 0, "fetched_at": now,
                    "error": str(e)[:200]}], ["accession"], ["status", "fetched_at", "error"])
                await s.commit()
            return str(e)
        by_symbol: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for pos in positions.values():
            t = lookup_ticker(self._tickers, pos.name)
            if t:  # share classes of one issuer (GOOGL/GOOG) add up under the first listed ticker
                by_symbol["US:" + t][0] += pos.shares
                by_symbol["US:" + t][1] += pos.value
        async with self.sf() as s:
            await s.execute(delete(InstitutionHolding).where(InstitutionHolding.accession == f.accession))
            rows = [{"accession": f.accession, "cik": f.cik, "period": f.period, "symbol": sym,
                     "shares": v[0], "value_usd": v[1]} for sym, v in by_symbol.items()]
            for i in range(0, len(rows), 400):
                await upsert(s, InstitutionHolding, rows[i:i + 400], ["accession", "symbol"], ["shares", "value_usd"])
            await upsert(s, InstitutionFiling, [{
                "accession": f.accession, "cik": f.cik, "filer": f.filer, "period": f.period, "filed_on": f.filed_on,
                "status": "stored", "positions": len(rows), "fetched_at": now, "error": None}], ["accession"],
                ["filer", "period", "filed_on", "status", "positions", "fetched_at", "error"])
            # keep the last KEEP_PERIODS quarters of this institution
            olds = list((await s.execute(select(InstitutionFiling).where(InstitutionFiling.cik == f.cik)
                                         .order_by(InstitutionFiling.period.desc()))).scalars())
            periods = sorted({o.period for o in olds}, reverse=True)[KEEP_PERIODS:]
            for o in olds:
                if o.period in periods:
                    await s.execute(delete(InstitutionHolding).where(InstitutionHolding.accession == o.accession))
                    await s.delete(o)
            await s.commit()
        self._dirty = True
        return None

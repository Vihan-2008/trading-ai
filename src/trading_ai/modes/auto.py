"""Automatic asset and symbol selection from market data (no AI, no network).

Investing ("index-like"): the most traded eligible instruments of the market, weighted by
sqrt(daily traded value) / volatility, so the biggest, steadiest names get the most, and no
single asset exceeds the hard `max_asset_weight`. Stablecoins, fiat and wrapped tokens are
excluded. To avoid needless trading, an asset already held stays selected while it is still in
the top 2 x count (hysteresis); a dropped asset is phased out (sold by the next rebalance).

Trading: the most liquid eligible symbols (tight spreads keep the fee bar low).

Smart-money tips (US only, from public disclosures: politicians' trades and big institutions' 13F
changes, see marketdata.smartmoney) nudge both: a candidate's score is multiplied by 1 + tip, where the
tip is at most +/- `smart_money.pick_weight` (30%). A tip counts only when at least two politicians or
(weighted) institutions agree on its direction: one member's single trade is noise. They arrive weeks
late, so they tilt a pick, never make one on their own, and the hard limits still decide what may be bought.

Everything here is deterministic and explainable; eligibility comes from the caller
(risk.limits.RiskLimits.is_eligible), so the hard limits still decide what may be bought.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_ai.core.models import Candle, Instrument, SmartSignal
from trading_ai.markets.catalog import CATALOG
from trading_ai.modes.config import AssetTarget, InvestingConfig, TradingConfig

INVEST_COUNT = {"crypto": 3, "us": 6, "in": 6}
TRADE_COUNT = {"crypto": 3, "us": 3, "in": 0}
REFRESH_DAYS = {"monthly": 30, "quarterly": 91}
CASH_LIKE_VOL = 0.06  # annualised; below this an "asset" is a money-market fund or a peg, i.e. cash
DIVERSIFY = 0.6  # stocks: a candidate moving with an already-picked one keeps 1 - 0.6 x correlation of its score
DIVERSIFY_MARKETS = ("us", "in")  # crypto is one asset class; spreading there only adds smaller coins
MIN_WEIGHT_CHANGE = 0.02  # smaller weight changes are not worth a new settings version
TIP_SHOWN = 0.25  # |signal score| from which a tip counts as "strong" (explanations, re-pick trigger)
TIP_MIN_SOURCES = 2  # politicians + weighted institutions on the tip's side before it counts at all
STALE_STOCK_DAYS = 10  # US instruments whose daily data stopped updating (e.g. a tip that faded) drop out

# Not investments: stablecoins, fiat, wrapped/bridged duplicates of other assets.
EXCLUDED_BASES = frozenset({
    "USDT", "USDC", "DAI", "TUSD", "PYUSD", "USDS", "FDUSD", "USDG", "RLUSD", "USDE", "USD1", "USDD", "USDP",
    "GUSD", "LUSD", "FRAX", "BUSD", "EURT", "EURC", "EURR", "EUROP", "UST", "USTC", "ZUSD",
    "EUR", "GBP", "AUD", "CAD", "CHF", "JPY", "USD",
    "WBTC", "WETH", "TBTC", "CBBTC", "STETH", "WSTETH", "METH", "CMETH", "BSOL", "MSOL", "JITOSOL",
})


@dataclass
class Candidate:
    symbol: str
    daily_value: float
    price: float | None = None
    spread_pct: float | None = None
    vol: float | None = None  # annualised volatility of daily returns, when history exists
    avg_value: float | None = None  # median daily traded value over ~30 days, when history exists
    returns: dict[float, float] | None = None  # daily log returns by candle time (for diversification)
    tip: float = 0.0  # smart-money tilt, already weighted: score x pick_weight, in [-pick_weight, pick_weight]
    tip_note: str | None = None  # what the tip is based on, for explanations

    @property
    def size(self) -> float:
        """Ranking/weighting measure: a month's median traded value beats one (noisy) day."""
        return self.avg_value if self.avg_value else self.daily_value


def _tipped(chosen: Iterable[Candidate]) -> str | None:
    notes = [f"{c.symbol.split(':', 1)[-1]} ({'+' if c.tip > 0 else ''}{c.tip:.0%}: {c.tip_note})"
             for c in chosen if c.tip_note]
    if not notes:
        return None
    return "smart-money tips (public disclosures, weeks old) tilted the scores: " + "; ".join(notes)


@dataclass
class Proposal:
    symbols: list[str]
    weights: dict[str, float] = field(default_factory=dict)  # investing only; sums to 1
    phase_out: list[str] = field(default_factory=list)
    explanation: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"symbols": self.symbols, "weights": self.weights, "phase_out": self.phase_out,
                "explanation": self.explanation}


def _base(symbol: str) -> str:
    s = symbol.split(":", 1)[-1]
    return s.split("/", 1)[0].upper()


def investable(c: Candidate, market: str) -> bool:
    if market == "crypto":
        if _base(c.symbol) in EXCLUDED_BASES:
            return False
        if c.price is not None and 0.97 <= c.price <= 1.03 and (c.vol is None or c.vol < 0.05):
            return False  # looks like a dollar-pegged token we do not know by name
    if c.vol is not None and c.vol < CASH_LIKE_VOL:
        return False  # money-market / liquid funds behave like cash, which the reserve already holds
    return c.daily_value > 0


def rank(cands: Iterable[Candidate], market: str, eligible: Callable[[Candidate], bool]) -> list[Candidate]:
    """Eligible, investable candidates, most traded first. Once daily history exists for some
    candidates, the ones without it (new listings, one-day volume spikes) are left out."""
    ok = [c for c in cands if investable(c, market) and eligible(c)]
    if any(c.avg_value for c in ok):
        ok = [c for c in ok if c.avg_value]
    if any(c.vol for c in ok):
        ok = [c for c in ok if c.vol]  # under ~30 days of history (new listings): not yet
    return sorted(ok, key=lambda c: (-c.size, c.symbol))


def _keep_and_fill(ranked: list[Candidate], n: int, current: Iterable[str]) -> list[str]:
    """Top n, but keep current picks that are still within the top 2n (fewer needless trades)."""
    order = [c.symbol for c in ranked]
    pos = {s: i for i, s in enumerate(order)}
    # callers pass held symbols first, then the whole list: dedupe or a held symbol is picked twice
    kept = [s for s in dict.fromkeys(current) if s in pos and pos[s] < 2 * n][:n]
    out = list(kept)
    for s in order:
        if len(out) >= n:
            break
        if s not in out:
            out.append(s)
    return sorted(out, key=lambda s: pos[s])


def correlation(a: dict[float, float] | None, b: dict[float, float] | None) -> float:
    """Pearson correlation of two daily return series on their common days (0 when too few)."""
    if not a or not b:
        return 0.0
    keys = [k for k in a if k in b]
    if len(keys) < 20:
        return 0.0
    xs, ys = [a[k] for k in keys], [b[k] for k in keys]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else 0.0


def _diverse(ranked: list[Candidate], sc: dict[str, float], n: int, kept: list[str]) -> list[str]:
    """Greedy: start from the kept picks, then repeatedly take the candidate with the best score after a
    penalty for moving with something already picked (so four banks do not crowd out the rest)."""
    by = {c.symbol: c for c in ranked}
    out = list(kept)
    pool = [c for c in ranked[: 3 * n] if c.symbol not in out]
    while len(out) < n and pool:
        def adj(c: Candidate) -> float:
            m = max((correlation(c.returns, by[s].returns) for s in out), default=0.0)
            return sc[c.symbol] * (1.0 - DIVERSIFY * max(0.0, m))
        best = max(pool, key=lambda c: (adj(c), c.symbol))
        out.append(best.symbol)
        pool.remove(best)
    return out


def scores(cands: list[Candidate]) -> dict[str, float]:
    """"Big and steady": sqrt(traded value) / volatility. Unknown volatility uses the median of the
    known ones (or 1 when none is known), so missing history neither helps nor hurts."""
    known = sorted(c.vol for c in cands if c.vol and c.vol > 0)
    fallback = known[len(known) // 2] if known else 1.0
    return {c.symbol: math.sqrt(max(c.size, 0.0)) / (c.vol if c.vol and c.vol > 0 else fallback) * (1.0 + c.tip)
            for c in cands}


def weights_for(chosen: list[Candidate], cap: float) -> dict[str, float]:
    """Weights proportional to `scores`, capped at `cap` per asset (excess spread over the others)."""
    if not chosen:
        return {}
    raw = scores(chosen)
    total = sum(raw.values()) or 1.0
    w = {s: v / total for s, v in raw.items()}
    cap = max(cap, 1.0 / len(w))  # a cap below an equal split is impossible to meet
    for _ in range(len(w)):
        over = {s: v for s, v in w.items() if v > cap + 1e-12}
        if not over:
            break
        excess = sum(v - cap for v in over.values())
        free = {s: v for s, v in w.items() if v < cap - 1e-12}
        for s in over:
            w[s] = cap
        fsum = sum(free.values())
        for s, v in free.items():
            w[s] = v + excess * (v / fsum if fsum > 0 else 1 / len(free))
    # 4 decimals that sum to exactly 1 (config validation is strict)
    r = {s: round(v, 4) for s, v in w.items()}
    top = max(r, key=lambda s: r[s])
    r[top] = round(r[top] + (1.0 - sum(r.values())), 4)
    return r


def propose_investing(cfg: InvestingConfig, market: str, ranked: list[Candidate], held: set[str],
                      max_asset_weight: float, budget: float | None = None) -> Proposal | None:
    """New assets/weights for an automatic investing book, or None when there is no usable data.

    `budget` (the money this book invests, in its currency) matters where only whole shares can be
    bought (NSE): an asset whose single share costs more than its slice of the budget could never be
    bought, so it is skipped in favour of the next candidate. Assets already held are never skipped."""
    prop = _propose_investing(cfg, market, ranked, held, max_asset_weight)
    if prop is None or not budget or budget <= 0 or CATALOG[market].fractional:
        return prop
    price = {c.symbol: c.price for c in ranked}
    skipped: list[str] = []
    pool = list(ranked)
    for _ in range(len(ranked)):
        too_big = [s for s in prop.symbols if s not in held and (price.get(s) or 0.0) > prop.weights[s] * budget]
        if not too_big:
            break
        pool = [c for c in pool if c.symbol not in too_big]
        nxt = _propose_investing(cfg, market, pool, held, max_asset_weight)
        if nxt is None:
            break  # not enough affordable assets left: keep the last workable list
        skipped += too_big
        prop = nxt
    if skipped:
        prop.explanation.append(
            f"skipped {', '.join(sorted(skipped))}: one share costs more than its slice of this book "
            f"({budget:,.0f}); a bigger book can hold them")
    return prop


def _propose_investing(cfg: InvestingConfig, market: str, ranked: list[Candidate], held: set[str],
                       max_asset_weight: float) -> Proposal | None:
    n = cfg.auto.count or INVEST_COUNT[market]
    if not ranked:
        return None
    current = [a.symbol for a in cfg.assets]
    # Long-term holdings: rank by "big and steady" (a very volatile coin needs far more traded value
    # to make the list), not by traded value alone.
    sc = scores(ranked)
    ranked = sorted(ranked, key=lambda c: (-sc[c.symbol], c.symbol))
    if market in DIVERSIFY_MARKETS and any(c.returns for c in ranked):
        pos = {c.symbol: i for i, c in enumerate(ranked)}
        kept = [s for s in dict.fromkeys([s for s in current if s in held] + current)
                if s in pos and pos[s] < 2 * n][:n]
        picks = sorted(_diverse(ranked, sc, n, kept), key=lambda s: pos[s])
    else:
        picks = _keep_and_fill(ranked, n, [s for s in current if s in held] + current)
    by = {c.symbol: c for c in ranked}
    chosen = [by[s] for s in picks]
    # weight x (1 - reserve) must stay within the hard per-asset limit
    cap = max_asset_weight / max(1e-9, 1.0 - cfg.cash_reserve_pct)
    if len(chosen) * min(1.0, cap) < 1.0 - 1e-9:
        return None  # too few eligible assets to stay within the per-asset hard limit
    w = weights_for(chosen, min(1.0, cap))
    dropped = sorted(({*current, *cfg.phase_out} & held) - set(picks))
    prop = Proposal(symbols=picks, weights=w, phase_out=dropped)
    vol_known = sum(1 for c in chosen if c.vol)
    prop.explanation.append(
        f"the {len(picks)} biggest, steadiest of {len(ranked)} eligible {market} instruments (traded value "
        f"adjusted for volatility{'' if vol_known else ', volatility not yet known'}"
        f"{', spread so they do not all move together' if market in DIVERSIFY_MARKETS else ''}); weights follow the same score"
        f", each at most {min(1.0, cap):.0%} of the invested money")
    if dropped:
        prop.explanation.append(f"phasing out {', '.join(dropped)}: dropped out of the top {2 * n}")
    note = _tipped(by[s] for s in picks)
    if note:
        prop.explanation.append(note)
    return prop


def propose_trading(cfg: TradingConfig, market: str, ranked: list[Candidate], held: set[str]) -> Proposal | None:
    n = cfg.auto.count or TRADE_COUNT.get(market, 0)
    if not ranked or n <= 0:
        return None
    ranked = sorted(ranked, key=lambda c: (-c.size * (1.0 + c.tip), c.symbol))
    picks = _keep_and_fill(ranked, n, [s for s in cfg.symbols if s in held] + list(cfg.symbols))
    for s in cfg.symbols:  # never drop a symbol with an open trade: its exits keep needing prices
        if s in held and s not in picks:
            picks.append(s)
    prop = Proposal(symbols=picks, explanation=[
        f"the {len(picks)} most traded eligible {market} symbols (tight spreads keep fees low)"])
    by = {c.symbol: c for c in ranked}
    note = _tipped(by[s] for s in picks if s in by)
    if note:
        prop.explanation.append(note)
    return prop


def investing_changed(cfg: InvestingConfig, prop: Proposal) -> bool:
    old = {a.symbol: a.weight for a in cfg.assets}
    if set(old) != set(prop.weights) or set(cfg.phase_out) != set(prop.phase_out):
        return True
    return any(abs(old[s] - prop.weights[s]) >= MIN_WEIGHT_CHANGE for s in old)


def apply_investing(cfg: InvestingConfig, prop: Proposal) -> InvestingConfig:
    data = cfg.model_dump()
    data["assets"] = [AssetTarget(symbol=s, weight=prop.weights[s]).model_dump() for s in prop.symbols]
    data["phase_out"] = list(prop.phase_out)
    return InvestingConfig.model_validate(data)


def apply_trading(cfg: TradingConfig, prop: Proposal) -> TradingConfig:
    data = cfg.model_dump()
    data["symbols"] = list(prop.symbols)
    return TradingConfig.model_validate(data)


# ---------------------------------------------------------------------- data
def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def tip_note(sig: SmartSignal) -> str:
    parts = []
    if sig.pol_buyers or sig.pol_sellers:
        parts.append(f"politicians {sig.pol_buyers} buying / {sig.pol_sellers} selling")
    if sig.inst_adds or sig.inst_cuts:
        parts.append(f"institutions adding {sig.inst_adds:g} / cutting {sig.inst_cuts:g} (weighted)")
    return ", ".join(parts) or "no detail"


def tip_backed(sig: SmartSignal) -> bool:
    """At least TIP_MIN_SOURCES politicians or (weighted) institutions on the side of the tip's score
    (the same rule that lets strong buying tips join the US candidates)."""
    if not math.isfinite(sig.score) or sig.score == 0:
        return False
    agree = sig.pol_buyers + sig.inst_adds if sig.score > 0 else sig.pol_sellers + sig.inst_cuts
    return agree >= TIP_MIN_SOURCES


async def load_tips(s: AsyncSession, market: str) -> dict[str, SmartSignal]:
    return {r.symbol: r for r in (await s.execute(select(SmartSignal).where(SmartSignal.market == market))).scalars()}


def tip_tags(cands: Iterable[Candidate]) -> list[str]:
    """Strong tips among candidates as ["NVDA+", "XOM-"] (load them with tip_weight=1): when this list
    changes, automatic books may re-pick early."""
    return sorted(f"{c.symbol.split(':', 1)[-1]}{'+' if c.tip > 0 else '-'}" for c in cands if c.tip_note)


async def load_candidates(s: AsyncSession, market: str, *, with_vol_top: int = 60, tip_weight: float = 0.0,
                          now: float | None = None) -> list[Candidate]:
    """Active instruments of a market with their liquidity; volatility for the most traded ones
    when daily history exists (stocks always, crypto only for symbols already tracked). With
    `tip_weight` > 0, smart-money tips for the market are attached (see the module docstring)."""
    rows = (await s.execute(select(Instrument).where(Instrument.market == market,
                                                     Instrument.active.is_(True)))).scalars()
    cutoff = None
    if now is not None and market == "us":
        cutoff = (datetime.fromtimestamp(now, UTC) - timedelta(days=STALE_STOCK_DAYS)).date().isoformat()
    tips = await load_tips(s, market) if tip_weight > 0 else {}
    out: list[Candidate] = []
    for r in rows:
        liq = r.liquidity or {}
        dv = _num(liq.get("daily_value"))
        if not dv or dv <= 0:
            continue
        if cutoff is not None and isinstance(liq.get("as_of"), str) and liq["as_of"] < cutoff:
            continue  # no fresh daily data: not followed any more
        c = Candidate(r.symbol, dv, _num(liq.get("price")), _num(liq.get("spread_pct")))
        sig = tips.get(r.symbol)
        if sig is not None and tip_backed(sig):
            c.tip = max(-1.0, min(1.0, sig.score)) * tip_weight
            if abs(sig.score) >= TIP_SHOWN:
                c.tip_note = tip_note(sig)
        out.append(c)
    out.sort(key=lambda c: -c.daily_value)
    for c in out[:with_vol_top]:
        bars = [(ts, cl, v) for ts, cl, v in (await s.execute(
            select(Candle.ts, Candle.close, Candle.volume).where(Candle.symbol == c.symbol, Candle.interval_min == 1440)
            .order_by(Candle.ts.desc()).limit(91))).all() if cl and cl > 0]
        closes = [cl for _, cl, _ in bars]
        values = sorted(cl * (v or 0.0) for _, cl, v in bars[:30])
        if len(bars) >= 21:
            # keyed by calendar day so markets with different session times still line up
            c.returns = {float(int(bars[i][0] // 86400)): math.log(bars[i][1] / bars[i + 1][1])
                         for i in range(len(bars) - 1)}
        if len(values) >= 20 and values[len(values) // 2] > 0:
            c.avg_value = values[len(values) // 2]
        if len(closes) >= 30:
            rets = [math.log(closes[i] / closes[i + 1]) for i in range(len(closes) - 1)]
            mean = sum(rets) / len(rets)
            sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1))
            c.vol = sd * math.sqrt(365 if market == "crypto" else 252)
    return out

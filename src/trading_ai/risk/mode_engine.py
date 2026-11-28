"""Deterministic pre-trade checks for book orders (v2). No I/O, no AI, no randomness.

Verdicts:
  fill    - every check passed; size given in `qty` / `notional`
  defer   - cannot act *yet* (no fresh price, market closed, condition not met). Order stays pending.
  reject  - a hard rule forbids it
  expire  - the order's decision expired before it could be filled (entries only)

Exits (reduce-only sells of a long, reduce-only buys of a short) are never blocked by pause, kill switch,
daily loss or halts. They only wait for a usable price: they defer, never reject, while the price is unavailable.

Paper short selling (trading books, markets that allow it): a sell with purpose "entry_short" opens or adds to
a short and goes through every new-exposure check a buy does, plus the short caps. A book holds one direction
per symbol: no buy while a short is open, no short while a long is open.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

from trading_ai.risk.limits import RiskLimits, ShortLimits

Verdict = Literal["fill", "defer", "reject", "expire"]
STOCK_GAP = 0.25  # a stock quote >25% from its last daily close waits for end-of-day data (split/bonus day)
SHORT_ENTRY = "entry_short"


@dataclass(frozen=True)
class PriceView:
    """What the ledger can observe right now for one instrument."""

    source: str  # book | iex_quote | iex_last | official_close | none
    bid: float | None
    ask: float | None
    last: float | None
    observed_ts: float | None  # when the price was valid at the venue
    session_date: str | None = None  # official_close: which session
    last_close: float | None = None  # sanity reference (latest candle close)
    session_open: bool = True

    @property
    def mid(self) -> float | None:
        if self.bid and self.ask and self.bid > 0 and self.ask >= self.bid:
            return (self.bid + self.ask) / 2
        return self.last


@dataclass(frozen=True)
class OrderView:
    book_mode: str  # investing|trading
    market: str
    symbol: str
    side: Literal["buy", "sell"]
    purpose: str
    notional: float | None
    qty: float | None
    reduce_only: bool
    created_at: float
    first_close_session: str  # earliest official close this order may trade at
    expires_at: float | None
    conditions: dict[str, Any]
    lot_size: float = 0.0


@dataclass(frozen=True)
class BookView:
    status: str  # active|paused|disabled
    halted: bool
    cash: float  # buying power: cash, but never more than equity minus gross exposure (short proceeds are owed)
    equity: float
    position_qty: float  # signed: negative while held short
    position_value: float  # absolute value of this symbol's position
    gross_exposure: float  # longs plus shorts, absolute
    open_positions: int
    day_start_equity: float
    day_start_contributed: float
    net_contributed: float
    orders_last_hour: int
    orders_today: int
    kill_switch: bool
    short_exposure: float = 0.0  # value of everything held short


@dataclass
class OrderDecision:
    verdict: Verdict
    reasons: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    qty: float = 0.0
    notional: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict, "reasons": self.reasons, "checks": self.checks,
                "qty": self.qty, "notional": self.notional}


def _chk(d: OrderDecision, name: str, ok: bool, value: Any = None, limit: Any = None) -> bool:
    d.checks.append({"check": name, "ok": bool(ok), "value": value, "limit": limit})
    return ok


def daily_loss(b: BookView) -> float:
    """Loss since the UTC day started, excluding capital added or removed today."""
    if b.day_start_equity <= 0:
        return 0.0
    flows = b.net_contributed - b.day_start_contributed
    return max(0.0, 1 - (b.equity - flows) / b.day_start_equity)


def evaluate_order(
    o: OrderView,
    b: BookView,
    p: PriceView,
    L: RiskLimits,
    user: dict[str, float],
    eligible: tuple[bool, str],
    now: float,
    *,
    short_allowed: tuple[bool, str] = (False, "short selling is not switched on"),
    short_limits: ShortLimits | None = None,
) -> OrderDecision:
    """`user` holds the active book config's limits (already validated <= hard limits). `short_allowed` says
    whether this book may open shorts (hard limit for the market AND the book's own setting)."""
    d = OrderDecision("reject")
    exit_order = o.reduce_only
    short_entry = o.side == "sell" and o.purpose == SHORT_ENTRY and not o.reduce_only

    # ---------------- price availability (applies to everything)
    def price_problem() -> str | None:
        if p.source == "none" or p.observed_ts is None:
            return "no price observed"
        if p.source == "official_close":
            # Only a session that closed after the order was created may fill it.
            if not p.session_date or p.session_date < o.first_close_session:
                return f"waiting for the official close of the {o.first_close_session} session"
            return None
        age = now - p.observed_ts
        if not _chk(d, "price_fresh", -60 <= age <= L.max_data_age_seconds, round(age, 1), L.max_data_age_seconds):
            return f"price is {age:.0f}s old (limit {L.max_data_age_seconds}s)"
        if not p.session_open:
            return "market session closed"
        if p.source in ("book", "iex_quote"):
            if not (p.bid and p.ask and 0 < p.bid <= p.ask):
                return "invalid quote"
            spread = (p.ask - p.bid) / ((p.ask + p.bid) / 2)
            cap = L.market(o.market).max_spread_pct if o.market != "crypto" else L.max_spread_pct
            if not _chk(d, "spread", spread <= cap, round(spread, 6), cap):
                return f"spread {spread:.3%} wider than {cap:.3%}"
        mid = p.mid
        if mid and p.last_close and p.last_close > 0:
            dev = abs(mid / p.last_close - 1)
            cap = L.max_price_deviation_pct if o.market == "crypto" else STOCK_GAP  # stocks: vs last DAILY close
            if not _chk(d, "price_sanity", dev <= cap, round(dev, 5), cap):
                return "quote far from the last close (possible unprocessed corporate action)"
        return None

    def exit_price_problem() -> str | None:
        """Exits never wait for a tight spread or a calm market: only a fresh, valid price is needed."""
        if p.source == "none" or p.observed_ts is None:
            return "no price observed"
        if p.source == "official_close":
            if not p.session_date or p.session_date < o.first_close_session:
                return f"waiting for the official close of the {o.first_close_session} session"
            return None
        age = now - p.observed_ts
        if not _chk(d, "price_fresh", -60 <= age <= L.max_data_age_seconds, round(age, 1), L.max_data_age_seconds):
            return f"price is {age:.0f}s old (limit {L.max_data_age_seconds}s)"
        if p.source in ("book", "iex_quote") and not (p.bid and p.ask and 0 < p.bid <= p.ask):
            return "invalid quote"
        if o.market != "crypto" and p.last_close and p.mid and abs(p.mid / p.last_close - 1) > STOCK_GAP:
            return "price gap vs the last daily close looks like an unprocessed split: waiting for end-of-day data"
        return None

    # ---------------- exits
    if exit_order:
        if o.qty is not None and not (math.isfinite(o.qty) and o.qty > 0):
            d.reasons.append("exit quantity must be positive")
            return d
        held = b.position_qty if o.side == "sell" else -b.position_qty  # what this exit can reduce
        if held <= 0:
            d.reasons.append("nothing to sell in this book" if o.side == "sell" else "no short to buy back in this book")
            return d
        prob = exit_price_problem()
        if prob:
            d.verdict = "defer"
            d.reasons.append(f"exit waiting: {prob}")
            return d
        qty = held if o.qty is None else min(o.qty, held)
        d.verdict, d.qty = "fill", qty
        d.reasons.append("reduce-only exit: always allowed")
        return d

    # ---------------- expiry (entries / purchases / rebalance legs)
    if o.expires_at is not None and now > o.expires_at:
        d.verdict = "expire"
        d.reasons.append("decision expired before a fillable price was available")
        return d

    # ---------------- sells that are not exits (investing rebalance trims)
    if o.side == "sell" and not short_entry:
        if b.status != "active" or b.kill_switch:
            d.reasons.append(f"book is {b.status if b.status != 'active' else 'blocked by the kill switch'}: "
                             "rebalance trims wait")
            return d
        if b.position_qty <= 0:
            d.reasons.append("nothing to sell in this book")
            return d
        prob = price_problem()
        if prob:
            d.verdict = "defer"
            d.reasons.append(prob)
            return d
        mid = p.mid or 0.0
        qty = (o.notional / mid) if (o.notional and mid > 0) else (o.qty or 0.0)
        qty = min(qty, b.position_qty)
        if o.lot_size > 0:
            qty = math.floor(qty / o.lot_size) * o.lot_size
        if qty <= 0:
            d.reasons.append("sell size rounds to zero shares")
            return d
        d.verdict, d.qty = "fill", qty
        d.reasons.append("rebalance trim within book holdings")
        return d

    # ---------------- new exposure (buys)
    blocked = []
    if not _chk(d, "kill_switch_off", not b.kill_switch):
        blocked.append("global kill switch active")
    if not _chk(d, "book_active", b.status == "active", b.status):
        blocked.append(f"book is {b.status}")
    if not _chk(d, "book_not_halted", not b.halted):
        blocked.append("book halted after a drawdown breach")
    ok_elig, why = eligible
    if not ok_elig and why.startswith("UNKNOWN"):
        _chk(d, "eligible", False, why)
        d.verdict = "defer"
        d.reasons.append("waiting for instrument data (liquidity/eligibility not yet known)")
        return d
    if not _chk(d, "eligible", ok_elig, why):
        blocked.append(f"not eligible: {why}")
    if o.book_mode == "trading" and not _chk(d, "market_allows_trading",
                                             L.market(o.market).trading_allowed or o.market == "crypto"):
        blocked.append(f"trading not allowed on market {o.market}")
    if short_entry:
        if o.book_mode != "trading":
            blocked.append("investing books never sell short")
        elif not _chk(d, "short_allowed", short_allowed[0], short_allowed[1]):
            blocked.append(short_allowed[1])
        if not _chk(d, "no_long_open", b.position_qty <= 0, b.position_qty):
            blocked.append("a long position in this symbol is open: close it before selling short")
    elif not _chk(d, "no_short_open", b.position_qty >= 0, b.position_qty):
        blocked.append("a short position in this symbol is open: buy it back before buying")
    if blocked:
        d.reasons += blocked
        return d

    prob = price_problem()
    if prob:
        d.verdict = "defer"
        d.reasons.append(prob)
        return d
    quoted = p.source in ("book", "iex_quote")
    if short_entry:
        price = p.bid if (p.bid and quoted) else (p.last or 0.0)
    else:
        price = p.ask if (p.ask and quoted) else (p.last or 0.0)
    if price <= 0:
        d.verdict = "defer"
        d.reasons.append("no usable price")
        return d

    cond = o.conditions or {}
    if short_entry and "min_price" in cond and not _chk(d, "min_price", price >= float(cond["min_price"]), price,
                                                        cond["min_price"]):
        d.verdict = "defer"
        d.reasons.append(f"price {price:g} below the decision's min entry {float(cond['min_price']):g}")
        return d
    if "max_price" in cond and not _chk(d, "max_price", price <= float(cond["max_price"]), price,
                                        cond["max_price"]):
        d.verdict = "defer"
        d.reasons.append(f"price {price:g} above the decision's max entry {float(cond['max_price']):g}")
        return d

    notional = float(o.notional or 0.0)
    equity = b.equity
    is_usd = o.market in ("crypto", "us")
    if o.book_mode == "trading":
        if not is_usd:
            d.reasons.append("trading limits are defined in USD only")
            return d
        dl = daily_loss(b)
        cap = min(user.get("max_daily_loss_pct", 1.0), L.max_daily_loss_pct)
        if not _chk(d, "daily_loss", dl < cap, round(dl, 5), cap):
            d.reasons.append(f"daily loss {dl:.2%} reached the {cap:.2%} limit: reduce-only")
            return d
        hour_cap = L.max_orders_per_hour
        if not _chk(d, "orders_per_hour", b.orders_last_hour < hour_cap, b.orders_last_hour, hour_cap):
            d.reasons.append("max orders per hour reached")
            return d
        max_order = min(user.get("max_order_notional", math.inf), L.max_order("trading", o.market, equity))
        pos_cap = min(user.get("max_position_pct", 1.0), L.max_position_pct) * equity - b.position_value
        exp_cap = min(user.get("max_exposure_pct", 1.0), L.max_gross_exposure_pct) * equity - b.gross_exposure
        caps = {"max_order_notional": max_order, "max_position_pct": pos_cap, "max_exposure_pct": exp_cap}
        if short_entry:
            sl = short_limits or L.market(o.market).short
            caps["max_short_position_pct"] = sl.max_short_position_pct * equity - b.position_value
            caps["max_short_exposure_pct"] = sl.max_short_exposure_pct * equity - b.short_exposure
    else:
        il = L.investing
        if not _chk(d, "orders_per_day", b.orders_today < il.max_orders_per_day, b.orders_today,
                    il.max_orders_per_day):
            d.reasons.append("max investing orders per day reached")
            return d
        max_order = min(user.get("max_order_notional", math.inf), L.max_order("investing", o.market, equity))
        weight_cap = il.max_asset_weight * equity - b.position_value
        reserve = user.get("cash_reserve_pct", 0.0) * equity
        caps = {"max_order_notional": max_order, "max_asset_weight": weight_cap,
                "cash_reserve": b.cash - reserve}
    fee_rate = float(cond.get("fee_rate", 0.01))
    caps["cash"] = b.cash / (1 + fee_rate)
    sized = notional
    for name, cap in caps.items():
        ok = _chk(d, name, sized <= cap + 1e-9, round(sized, 2), round(cap, 2))
        if not ok:
            sized = max(0.0, cap)
            d.reasons.append(f"resized by {name} to {sized:,.2f}")
    min_notional = max(L.min_order(o.market), user.get("min_order_notional", 0.0))
    qty = sized / price
    if o.lot_size > 0:
        qty = math.floor(qty / o.lot_size) * o.lot_size
        sized = qty * price
    # qty > 0 too: where the venue minimum is 0 (NSE), a lot-rounded size of zero shares would
    # otherwise pass and reach the ledger as an empty fill.
    if not _chk(d, "min_order_notional", qty > 0 and sized >= min_notional, round(sized, 2), min_notional):
        d.reasons.append("size below the minimum order (or less than one share)")
        return d
    d.verdict, d.qty, d.notional = "fill", qty, sized
    if not d.reasons:
        d.reasons.append("within limits")
    return d

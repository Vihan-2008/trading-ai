"""How a paper fill becomes a real-money order proposal. Pure functions: no I/O, no state.

Only typed fields are read from a paper fill (symbol, side, quantity, price, notional, effect, ids, the order's purpose
code). No text field is read, so nothing an AI or a news item wrote can reach the size of a real order. Every size is
computed from numbers and then clamped by the caps in `live_limits.yaml`; a cap can only make an order smaller.
"""

from __future__ import annotations

import base64
import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from trading_ai.live.broker.base import Instrument
from trading_ai.live.limits import MarketLimits

ZERO = Decimal(0)
BPS = Decimal(10_000)
WHOLE_EXIT = Decimal("0.999")  # paper closed (almost) all of it: close all of the live position too


@dataclass(frozen=True)
class PaperFillIn:
    id: int
    book_id: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    notional: Decimal
    effect: str | None
    ts: float
    purpose: str | None


@dataclass(frozen=True)
class Sized:
    state: str  # shadow_logged | rejected_by_gate | skipped_too_small | stale | not_mirrored
    reason: str | None
    qty: Decimal = ZERO
    notional: Decimal = ZERO
    limit_price: Decimal | None = None
    ref_price: Decimal | None = None


def to_decimal(v: Any) -> Decimal | None:
    """A finite number or None. NaN, infinities and non-numbers are refused."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def client_order_id(book: str, source_fill_id: int | None, leg: str) -> str:
    """Deterministic: one paper fill and leg can only ever produce one id (the journal keeps it unique)."""
    digest = hashlib.sha256(f"{book}|{source_fill_id}|{leg}".encode()).digest()
    return "ta" + base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:30]


def kind(f: PaperFillIn) -> str:
    """entry | exit | not_copied: what this paper fill means for a long-only, unlevered live book."""
    if f.purpose == "exit_flatten":
        return "human_flatten"
    if f.purpose is not None and f.purpose.startswith("lab_"):
        return "not_copied"
    if f.side == "buy" and f.effect in ("open", None):
        return "entry"
    if f.side == "sell" and f.effect in ("close", None):
        return "exit"
    return "not_copied"  # a short sale or a short cover: never copied to real money


def invalid(f: PaperFillIn) -> str | None:
    if f.side not in ("buy", "sell"):
        return "invalid paper fill: side"
    if f.effect not in (None, "open", "close"):
        return "invalid paper fill: effect"
    for name, v in (("quantity", f.qty), ("price", f.price), ("notional", f.notional)):
        if not v.is_finite() or v <= 0:
            return f"invalid paper fill: {name}"
    if not math.isfinite(f.ts):
        return "invalid paper fill: time"
    return None


def _collar(ref: Decimal, side: str, caps: MarketLimits, inst: Instrument) -> Decimal:
    k = caps.max_collar_bps / BPS
    raw = ref * (1 + k) if side == "buy" else ref * (1 - k)
    return inst.round_price(raw, "buy" if side == "buy" else "sell")


def size_entry(f: PaperFillIn, paper_equity: Decimal | None, live_equity: Decimal, caps: MarketLimits,
               usage: dict[str, Any], deployed: Decimal, cash: Decimal, inst: Instrument, age_s: float) -> Sized:
    if Decimal(str(age_s)) > caps.max_proposal_age_s:
        return Sized("stale", f"paper fill is {age_s:.0f} s old (limit {caps.max_proposal_age_s} s)")
    if usage["orders_today"] >= caps.max_orders_per_day:
        return Sized("rejected_by_gate", f"orders today at the cap ({caps.max_orders_per_day})")
    if paper_equity is None or paper_equity <= 0:
        return Sized("rejected_by_gate", "the paper book's equity is unknown")
    target = f.notional / paper_equity * live_equity
    rooms = {
        "largest single order": caps.max_order_notional,
        "bought today": caps.max_buy_notional_per_day - usage["buy_notional_today"],
        "held in positions": caps.max_deployed - deployed,
        "cash": cash,
    }
    bound, room = min(rooms.items(), key=lambda kv: kv[1])
    if room <= 0:
        return Sized("rejected_by_gate", f"no room left under '{bound}'")
    notional = min(target, room)
    limit = _collar(f.price, "buy", caps, inst)
    if limit <= 0:
        return Sized("rejected_by_gate", "no valid limit price")
    qty = inst.floor_qty(notional / limit)  # sized at the worst price the order may pay, so no cap is crossed
    value = qty * f.price
    if qty <= 0 or value < inst.min_notional:
        why = f"order value {value:.2f} is below the smallest order the venue accepts ({inst.min_notional})"
        return Sized("skipped_too_small", why + (f" (limited by '{bound}')" if room < target else ""), qty, value,
                     limit, f.price)
    return Sized("shadow_logged", f"limited by '{bound}'" if room < target else None, qty, value, limit, f.price)


def size_exit(f: PaperFillIn, paper_position_before: Decimal, live_qty: Decimal, caps: MarketLimits,
              inst: Instrument) -> Sized:
    """Sell the same fraction of the live position that paper sold. Exits are never blocked by entry caps."""
    if live_qty <= 0:
        return Sized("not_mirrored", "the live book holds none of this")
    frac = Decimal(1) if paper_position_before <= 0 else min(Decimal(1), f.qty / paper_position_before)
    qty = live_qty if frac >= WHOLE_EXIT else inst.floor_qty(live_qty * frac)
    if (live_qty - qty) * f.price < inst.min_notional:  # never leave an unsellable remainder
        qty = live_qty
    if qty <= 0:
        return Sized("skipped_too_small", "the share to sell rounds to nothing")
    return Sized("shadow_logged", None, qty, qty * f.price, _collar(f.price, "sell", caps, inst), f.price)


def size_level_exit(live_qty: Decimal, ref: Decimal, caps: MarketLimits, inst: Instrument) -> Sized:
    """Paper no longer holds the symbol but the live book does: close all of it."""
    if live_qty <= 0:
        return Sized("not_mirrored", "nothing held")
    return Sized("shadow_logged", "paper book is flat in this symbol", live_qty, live_qty * ref,
                 _collar(ref, "sell", caps, inst), ref)

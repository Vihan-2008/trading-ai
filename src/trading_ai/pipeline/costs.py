"""Market-specific round-trip cost per unit: fee, spread and depth slippage.

Inputs are the live order book (bids, asks as [price, qty] lists, best first) and the ticker spread. Nothing is
guessed: a missing or too-thin book returns None, and the plan is rejected with that reason.

Assumptions (not measured, see STAGE3_DESIGN.md R5.4):
  * taker fee comes from configuration (default 0.80%, Kraken Pro Tier 1 taker; sources disagree on other tiers).
  * a round trip pays the taker fee twice (entry and exit).
  * the exit fills against the book on the same side as the entry, so slippage is counted on both legs.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class CostEstimate:
    per_unit: float  # round-trip cost in price units per unit of base asset
    fee_per_unit: float
    spread_per_unit: float
    slippage_per_unit: float


def _walk_book(levels: list[list[float]], qty: float) -> float | None:
    """Average fill price for buying (asks) or selling (bids) qty against the levels, or None if the book is too thin."""
    remaining = qty
    cost = 0.0
    for price, size in levels:
        take = min(remaining, size)
        cost += take * price
        remaining -= take
        if remaining <= 0:
            return cost / qty
    return None


def estimate(
    *,
    entry: float,
    bids: list[list[float]],
    asks: list[list[float]],
    order_notional: float,
    taker_fee: float,
) -> CostEstimate | str:
    if not (math.isfinite(entry) and entry > 0):
        return "entry price not usable"
    if not bids or not asks:
        return "no order book"
    best_bid, best_ask = bids[0][0], asks[0][0]
    if not (math.isfinite(best_bid) and math.isfinite(best_ask) and 0 < best_bid <= best_ask):
        return "order book not usable"
    qty = order_notional / entry
    buy_avg = _walk_book(asks, qty)
    sell_avg = _walk_book(bids, qty)
    if buy_avg is None or sell_avg is None:
        return "insufficient depth for the order"
    spread = best_ask - best_bid
    slippage = max(0.0, buy_avg - best_ask) + max(0.0, best_bid - sell_avg)
    fee = 2 * taker_fee * entry
    total = fee + spread + slippage
    if not math.isfinite(total):
        return "cost not finite"
    return CostEstimate(per_unit=total, fee_per_unit=fee, spread_per_unit=spread, slippage_per_unit=slippage)

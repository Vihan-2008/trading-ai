"""Simulated market-order fills against a snapshot of the public order book."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

BOOK_EXHAUSTED_PENALTY_BPS = 25.0


@dataclass(frozen=True)
class SimFill:
    side: Literal["buy", "sell"]
    qty: float
    avg_price: float
    notional: float
    fee: float
    slippage_bps: float
    book_exhausted: bool
    fee_detail: dict[str, Any] | None = None


def price_from_quote(
    side: Literal["buy", "sell"],
    bid: float | None,
    ask: float | None,
    last: float,
    slippage_bps: float,
    assumed_half_spread_bps: float,
) -> tuple[float, float, str]:
    """(fill price, reference mid, source) for a stock order against a single-venue quote.
    Without a two-sided quote, the last trade plus an assumed half spread is used (labelled)."""
    sign = 1 if side == "buy" else -1
    if bid and ask and 0 < bid <= ask:
        base = ask if side == "buy" else bid
        mid = (bid + ask) / 2
        src = "iex_quote"
    else:
        base = last * (1 + sign * assumed_half_spread_bps / 1e4)
        mid = last
        src = "iex_last+assumed_spread"
    return base * (1 + sign * slippage_bps / 1e4), mid, src


def price_from_close(side: Literal["buy", "sell"], close: float, slippage_bps: float) -> float:
    """NSE post-close session: trades at the official closing price; slippage is conservative."""
    sign = 1 if side == "buy" else -1
    return close * (1 + sign * slippage_bps / 1e4)


class PaperExecutor:
    def __init__(self, fee_bps: float, extra_slippage_bps: float) -> None:
        self.fee_bps = fee_bps
        self.extra_slippage_bps = extra_slippage_bps

    def simulate_market_order(
        self,
        side: Literal["buy", "sell"],
        qty: float,
        bids: Sequence[Sequence[float]],
        asks: Sequence[Sequence[float]],
    ) -> SimFill | None:
        if qty <= 0:
            return None
        levels = asks if side == "buy" else bids
        if not levels:
            return None
        best = float(levels[0][0])
        remaining = qty
        cost = 0.0
        for price, size, *_ in levels:
            take = min(remaining, float(size))
            cost += take * float(price)
            remaining -= take
            if remaining <= 1e-15:
                remaining = 0.0
                break
        exhausted = remaining > 0
        if exhausted:
            worst = float(levels[-1][0])
            sign = 1 if side == "buy" else -1
            cost += remaining * worst * (1 + sign * BOOK_EXHAUSTED_PENALTY_BPS / 1e4)
        avg = cost / qty
        sign = 1 if side == "buy" else -1
        avg *= 1 + sign * self.extra_slippage_bps / 1e4
        notional = avg * qty
        fee = notional * self.fee_bps / 1e4
        slip = sign * (avg / best - 1) * 1e4
        return SimFill(side, qty, avg, notional, fee, slip, exhausted)

"""What a broker adapter must provide (docs/LIVE_TRADING_DESIGN.md, section 3.6). No broker is assumed here.

Every order is a limit order: `LiveOrderRequest.limit_price` is required and there is no other order type.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Literal, Protocol

Side = Literal["buy", "sell"]
TimeInForce = Literal["ioc", "day"]


@dataclass(frozen=True)
class Instrument:
    symbol: str
    lot_size: Decimal  # smallest quantity step; 1 for whole shares
    tick_size: Decimal
    min_notional: Decimal

    def floor_qty(self, qty: Decimal) -> Decimal:
        if self.lot_size <= 0:
            return qty
        return (qty / self.lot_size).to_integral_value(rounding=ROUND_DOWN) * self.lot_size

    def round_price(self, price: Decimal, side: Side) -> Decimal:
        """Round towards the side's own interest: a buy limit down, a sell limit up, so the collar is never widened."""
        if self.tick_size <= 0:
            return price
        steps = price / self.tick_size
        rounding = ROUND_DOWN if side == "buy" else ROUND_UP
        return steps.to_integral_value(rounding=rounding) * self.tick_size


@dataclass(frozen=True)
class LiveOrderRequest:
    book: str
    symbol: str
    side: Side
    qty: Decimal
    limit_price: Decimal  # required: every order is a limit order
    cid: str
    tif: TimeInForce
    reduce_only: bool = False


@dataclass(frozen=True)
class BrokerOrder:
    cid: str
    broker_order_id: str
    state: Literal["open", "partially_filled", "filled", "cancelled", "rejected"]
    filled_qty: Decimal


@dataclass(frozen=True)
class BrokerFill:
    fill_id: str
    cid: str
    qty: Decimal
    price: Decimal
    fee: Decimal
    fee_asset: str
    ts: float


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal
    ts: float


@dataclass(frozen=True)
class Balances:
    settled_cash: Decimal
    unsettled_cash: Decimal
    positions: dict[str, Decimal] = field(default_factory=dict)


class BrokerAdapter(Protocol):
    name: str
    # Fixed, tested set of endpoint names. Only trading and read-only endpoints, never money movement.
    ALLOWED_ENDPOINTS: frozenset[str]

    async def submit_limit(self, order: LiveOrderRequest) -> BrokerOrder: ...
    async def get_order(self, cid: str) -> BrokerOrder | None: ...
    async def list_open_orders(self) -> list[BrokerOrder]: ...
    async def list_fills(self, since: float) -> list[BrokerFill]: ...
    async def cancel(self, cid: str) -> None: ...
    async def balances(self) -> Balances: ...
    async def quote(self, symbol: str) -> Quote: ...
    async def instrument(self, symbol: str) -> Instrument: ...

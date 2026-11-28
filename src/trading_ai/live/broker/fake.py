"""In-memory broker for tests and for shadow mode. It never touches a network.

Phase 1 uses only `instrument()` (lot size, tick, minimum order) to size shadow orders. The order methods exist so the
lifecycle of Phase 2 can be tested against it, with fault injection for timeouts.
"""

from __future__ import annotations

import itertools
from decimal import Decimal

from trading_ai.live.broker.base import (
    Balances,
    BrokerFill,
    BrokerOrder,
    Instrument,
    LiveOrderRequest,
    Quote,
)

# Conservative venue rules per market until a real adapter reports the real ones.
DEFAULT_RULES: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "crypto": (Decimal("0.00000001"), Decimal("0.01"), Decimal("5")),
    "us": (Decimal("0.000001"), Decimal("0.01"), Decimal("1")),
    "in": (Decimal("1"), Decimal("0.05"), Decimal("1")),
}


class BrokerTimeout(Exception):
    """The request may or may not have reached the broker."""


class FakeBroker:
    name = "fake"
    ALLOWED_ENDPOINTS: frozenset[str] = frozenset()  # it has no endpoints at all

    def __init__(self, market: str, cash: Decimal = Decimal(0)):
        self.market = market
        self.cash = cash
        self.instruments: dict[str, Instrument] = {}
        self.quotes: dict[str, Quote] = {}
        self.orders: dict[str, BrokerOrder] = {}
        self.fills: list[BrokerFill] = []
        self.timeout_next_submit: str | None = None  # None | "before" | "after" (accepted, then timed out)
        self._ids = itertools.count(1)

    async def instrument(self, symbol: str) -> Instrument:
        if symbol in self.instruments:
            return self.instruments[symbol]
        lot, tick, min_notional = DEFAULT_RULES[self.market]
        return Instrument(symbol, lot, tick, min_notional)

    async def quote(self, symbol: str) -> Quote:
        return self.quotes[symbol]

    async def submit_limit(self, order: LiveOrderRequest) -> BrokerOrder:
        mode, self.timeout_next_submit = self.timeout_next_submit, None
        if mode == "before":
            raise BrokerTimeout(order.cid)
        if order.cid in self.orders:  # a real venue enforces unique client ids the same way
            raise ValueError(f"duplicate client order id {order.cid}")
        placed = BrokerOrder(order.cid, f"F{next(self._ids)}", "open", Decimal(0))
        self.orders[order.cid] = placed
        if mode == "after":
            raise BrokerTimeout(order.cid)
        return placed

    async def get_order(self, cid: str) -> BrokerOrder | None:
        return self.orders.get(cid)

    async def list_open_orders(self) -> list[BrokerOrder]:
        return [o for o in self.orders.values() if o.state in ("open", "partially_filled")]

    async def list_fills(self, since: float) -> list[BrokerFill]:
        return [f for f in self.fills if f.ts >= since]

    async def cancel(self, cid: str) -> None:
        o = self.orders.get(cid)
        if o is not None and o.state in ("open", "partially_filled"):
            self.orders[cid] = BrokerOrder(o.cid, o.broker_order_id, "cancelled", o.filled_qty)

    async def balances(self) -> Balances:
        return Balances(self.cash, Decimal(0), {})

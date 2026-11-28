"""Load and hash `live_limits.yaml`: the human-set caps for real-money trading. Read only; nothing in src writes it.

A missing key, an unknown key or a parse error refuses the whole file, so the executor will not start on a file it does
not fully understand. Every cap is a Decimal. Nothing outside this file (database, AI, dashboard) can raise one.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from trading_ai.markets.catalog import CATALOG

Stage = Literal["off", "shadow", "approve", "autonomous"]

# The only real-money books there may be, per market. India is end-of-day data only, so it has no trading book; the
# Lab has none either. Each live book copies the paper book with the same name after "live:".
LIVE_BOOKS: dict[str, tuple[str, ...]] = {
    "crypto": ("live:trading:crypto", "live:investing:crypto"),
    "us": ("live:trading:us", "live:investing:us"),
    "in": ("live:investing:in",),
}

Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BookSpec(_Strict):
    symbols: tuple[str, ...]


class MarketLimits(_Strict):
    enabled: bool
    max_stage: Stage
    adapter: str | None
    key_scope_attested: bool
    currency: str
    max_allocated: Money
    max_order_notional: Money
    max_orders_per_day: Count
    max_buy_notional_per_day: Money
    max_deployed: Money
    max_daily_loss: Money
    max_total_loss: Money
    max_consecutive_losses: Count
    max_collar_bps: Annotated[Decimal, Field(ge=0, le=500, allow_inf_nan=False)]
    max_quote_age_s: Money
    max_price_disagreement_bps: Money
    max_proposal_age_s: Money
    max_broker_errors_per_10min: Count
    stop_loss_pct: Annotated[Decimal, Field(ge=0, lt=1, allow_inf_nan=False)]
    books: dict[str, BookSpec]

    @field_validator("max_stage", mode="before")
    @classmethod
    def _yaml_off(cls, v: object) -> object:
        # YAML 1.1 reads a bare `off` as false. Only that reading is accepted; `on`/true is an error.
        return "off" if v is False else v


class LiveLimits(_Strict):
    version: Literal[1]
    markets: dict[str, MarketLimits]

    @model_validator(mode="after")
    def _check(self) -> LiveLimits:
        if set(self.markets) != set(LIVE_BOOKS):
            raise ValueError(f"markets must be exactly {sorted(LIVE_BOOKS)}")
        for m, ml in self.markets.items():
            if ml.currency != CATALOG[m].currency:
                raise ValueError(f"{m}: currency must be {CATALOG[m].currency}")
            for b, spec in ml.books.items():
                if b not in LIVE_BOOKS[m]:
                    raise ValueError(f"{m}: {b} is not a real-money book of this market ({', '.join(LIVE_BOOKS[m])})")
                for sym in spec.symbols:
                    if not sym or sym != sym.strip():
                        raise ValueError(f"{b}: malformed symbol {sym!r}")
            if ml.max_deployed > ml.max_allocated:
                raise ValueError(f"{m}: max_deployed cannot exceed max_allocated")
        return self

    def market_of_book(self, book: str) -> str:
        for m, ids in LIVE_BOOKS.items():
            if book in ids:
                return m
        raise KeyError(book)


def source_book(live_book: str) -> str:
    """`live:trading:crypto` copies the paper book `trading:crypto`."""
    if not live_book.startswith("live:"):
        raise ValueError(live_book)
    return live_book[len("live:"):]


def load_live_limits(path: Path) -> tuple[LiveLimits, str]:
    """Return (limits, sha256 of the file's bytes). Never writes the file."""
    raw = Path(path).read_bytes()
    data = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{Path(path).name}: expected a mapping")
    return LiveLimits.model_validate(data), hashlib.sha256(raw).hexdigest()

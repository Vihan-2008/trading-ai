"""Database schema. Timestamps are UTC epoch seconds (float) so SQLite and PostgreSQL behave the same."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Boolean, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- market data
class Candle(Base):
    __tablename__ = "candles"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    interval_min: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[float] = mapped_column(Float, primary_key=True)  # candle open time
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)


class MarketSnapshot(Base):
    """Latest top-of-book + depth per symbol (one row per symbol, upserted)."""

    __tablename__ = "market_snapshots"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    ts: Mapped[float] = mapped_column(Float)
    bid: Mapped[float] = mapped_column(Float)
    ask: Mapped[float] = mapped_column(Float)
    last: Mapped[float] = mapped_column(Float)
    bids: Mapped[list[Any]] = mapped_column(JSON)  # [[price, qty], ...] best first
    asks: Mapped[list[Any]] = mapped_column(JSON)


# ---------------------------------------------------------------- ops
class Heartbeat(Base):
    __tablename__ = "heartbeats"
    service: Mapped[str] = mapped_column(String(32), primary_key=True)
    ts: Mapped[float] = mapped_column(Float)
    pid: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    info: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class SystemState(Base):
    """Key/value flags. Written by risk engine (kill_switch) and supervisor (trading_paused)."""

    __tablename__ = "system_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON)
    updated_at: Mapped[float] = mapped_column(Float)
    updated_by: Mapped[str] = mapped_column(String(32))


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    service: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))  # info|warning|error|critical
    kind: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    analysis: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


# ---------------------------------------------------------------- AI layer (advisory)
class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    agent: Mapped[str] = mapped_column(String(32), index=True)
    used_llm: Mapped[bool] = mapped_column(Boolean, default=False)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class OrderIntent(Base):
    """A *request* from the strategy agent. Only the risk engine can turn it into a fill."""

    __tablename__ = "order_intents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[float] = mapped_column(Float)
    symbol: Mapped[str] = mapped_column(String(32))
    target_weight: Mapped[float] = mapped_column(Float)
    strategy_version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    reason: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    processed_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class Evaluation(Base):
    __tablename__ = "evaluations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    scope: Mapped[str] = mapped_column(String(32))
    strategy_version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON)
    commentary: Mapped[str | None] = mapped_column(Text, nullable=True)


class StrategyVersion(Base):
    """Immutable strategy versions. Params never change after insert; only status moves."""

    __tablename__ = "strategy_versions"
    __table_args__ = (UniqueConstraint("params_hash", name="uq_strategy_params_hash"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_name: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    params_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), index=True)
    parent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    replaced_version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float)
    created_by: Mapped[str] = mapped_column(String(32))
    promoted_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    backtest: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class StrategyEvent(Base):
    __tablename__ = "strategy_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    event: Mapped[str] = mapped_column(String(32))
    version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


# ---------------------------------------------------------------- deterministic core (risk-owned)
class RiskDecisionRow(Base):
    __tablename__ = "risk_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    intent_id: Mapped[int] = mapped_column(Integer, index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    outcome: Mapped[str] = mapped_column(String(16))  # approved|resized|rejected|noop
    requested_weight: Mapped[float] = mapped_column(Float)
    approved_weight: Mapped[float] = mapped_column(Float)
    side: Mapped[str | None] = mapped_column(String(4), nullable=True)
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    notional: Mapped[float] = mapped_column(Float, default=0.0)
    reasons: Mapped[list[str]] = mapped_column(JSON)
    limits_hash: Mapped[str] = mapped_column(String(64))


class FillRow(Base):
    __tablename__ = "fills"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    intent_id: Mapped[int] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    notional: Mapped[float] = mapped_column(Float)
    fee: Mapped[float] = mapped_column(Float)
    slippage_bps: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    strategy_version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Position(Base):
    __tablename__ = "positions"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    qty: Mapped[float] = mapped_column(Float, default=0.0)
    avg_price: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[float] = mapped_column(Float)


class Account(Base):
    __tablename__ = "account"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cash: Mapped[float] = mapped_column(Float)
    starting_cash: Mapped[float] = mapped_column(Float)
    peak_equity: Mapped[float] = mapped_column(Float)
    day: Mapped[str] = mapped_column(String(10))
    day_start_equity: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)


class PortfolioSnapshot(Base):
    __tablename__ = "portfolio_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    equity: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    gross_exposure: Mapped[float] = mapped_column(Float)
    drawdown: Mapped[float] = mapped_column(Float)
    prices: Mapped[dict[str, float]] = mapped_column(JSON)
    strategy_version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


Index("ix_candles_symbol_ts", Candle.symbol, Candle.interval_min, Candle.ts)


class AgentStatus(Base):
    """Live status of every bot, one row each. Written by the process that runs the bot."""

    __tablename__ = "agent_status"
    agent: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    current_task: Mapped[str | None] = mapped_column(String(200), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    strategy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_activity: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_success: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


# ================================================================ v2: modes x markets
# A *book* is one ledger: (mode, market). Modes: investing | trading. Markets: crypto | us | in.
# Each book holds cash in its market's currency (USD for crypto and US stocks, INR for NSE).
# Only the risk/ledger service writes books, book_positions, paper_fills, protective_orders and
# applies cash_movements. Other processes write *requests* (orders, movements, controls).


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    applied_at: Mapped[float] = mapped_column(Float)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class Instrument(Base):
    """Tradable universe. Refreshed by the data services; the hard-limit file decides eligibility."""

    __tablename__ = "instruments"
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)  # BTC/USD, US:AAPL, NSE:INFY
    market: Mapped[str] = mapped_column(String(8), index=True)  # crypto | us | in
    currency: Mapped[str] = mapped_column(String(3))
    name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    source_id: Mapped[str] = mapped_column(String(64))  # kraken pair / tiingo ticker / NSE symbol
    isin: Mapped[str | None] = mapped_column(String(16), nullable=True)
    lot_size: Mapped[float] = mapped_column(Float, default=0.0)  # 0 = fractional allowed
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    liquidity: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


class Quote(Base):
    """Latest observed price per instrument for markets without a public order book (stocks).

    `kind` says what the price is: iex_quote (bid/ask), iex_last, official_close (NSE bhavcopy)...
    `session_date` is set for end-of-day prices. Never synthesised: absent data = no row."""

    __tablename__ = "quotes"
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)
    ts: Mapped[float] = mapped_column(Float)  # when the price was valid at the venue
    received_at: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(24))
    bid: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask: Mapped[float | None] = mapped_column(Float, nullable=True)
    last: Mapped[float] = mapped_column(Float)
    session_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    source: Mapped[str] = mapped_column(String(32))


class FxRate(Base):
    __tablename__ = "fx_rates"
    pair: Mapped[str] = mapped_column(String(7), primary_key=True)  # USDINR
    date: Mapped[str] = mapped_column(String(10), primary_key=True)
    rate: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(32))
    fetched_at: Mapped[float] = mapped_column(Float)


class CorporateAction(Base):
    """Splits, bonuses and dividends that change a holding. Detected by the data services, applied
    once by the ledger (`applied_at`). kind: split | dividend | suspect (unexplained gap: blocks new
    buys of the symbol until reviewed)."""

    __tablename__ = "corporate_actions"
    __table_args__ = (UniqueConstraint("symbol", "ex_date", "kind", name="uq_corporate_action"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(48), index=True)
    ex_date: Mapped[str] = mapped_column(String(10))
    kind: Mapped[str] = mapped_column(String(12))
    value: Mapped[float] = mapped_column(Float)  # split: new shares per old share; dividend: cash/share
    currency: Mapped[str] = mapped_column(String(3))
    source: Mapped[str] = mapped_column(String(48))
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    detected_at: Mapped[float] = mapped_column(Float)
    applied_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    applied: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class Book(Base):
    __tablename__ = "books"
    id: Mapped[str] = mapped_column(String(24), primary_key=True)  # "investing:crypto"
    mode: Mapped[str] = mapped_column(String(12))
    market: Mapped[str] = mapped_column(String(8))
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(12), default="active")  # active|paused|disabled
    halted_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    cash: Mapped[float] = mapped_column(Float, default=0.0)
    net_contributed: Mapped[float] = mapped_column(Float, default=0.0)  # external capital in - out
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    fees_paid: Mapped[float] = mapped_column(Float, default=0.0)
    peak_equity: Mapped[float] = mapped_column(Float, default=0.0)
    day: Mapped[str] = mapped_column(String(10), default="")
    day_start_equity: Mapped[float] = mapped_column(Float, default=0.0)
    day_start_contributed: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)


class BookPosition(Base):
    __tablename__ = "book_positions"
    book_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)
    qty: Mapped[float] = mapped_column(Float, default=0.0)
    avg_price: Mapped[float] = mapped_column(Float, default=0.0)  # cost basis incl. buy fees
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    opened_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_decision_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


class CashMovement(Base):
    """External capital and transfers. Requested by the API; applied only by the ledger service."""

    __tablename__ = "cash_movements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    kind: Mapped[str] = mapped_column(String(24))
    # initial_allocation | contribution | capital_out | transfer_in | transfer_out | migration_opening
    amount: Mapped[float] = mapped_column(Float)  # signed, in the book's currency
    transfer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fx: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|applied|rejected
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    requested_by: Mapped[str] = mapped_column(String(16))
    requested_at: Mapped[float] = mapped_column(Float)
    applied_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class ModeConfig(Base):
    """Versioned user configuration per book. Never updated in place; the newest version is active."""

    __tablename__ = "mode_configs"
    __table_args__ = (UniqueConstraint("book_id", "version", name="uq_mode_config_version"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    version: Mapped[int] = mapped_column(Integer)
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    config_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float)
    created_by: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)


class BookControl(Base):
    """Desired state of a book, set by the user. The ledger service applies its effects."""

    __tablename__ = "book_controls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    action: Mapped[str] = mapped_column(String(16))  # enable|pause|resume|disable|reset_halt
    flatten: Mapped[bool] = mapped_column(Boolean, default=False)
    requested_at: Mapped[float] = mapped_column(Float)
    requested_by: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|applied|rejected
    applied_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    effects: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class PaperOrder(Base):
    __tablename__ = "paper_orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    symbol: Mapped[str] = mapped_column(String(48))
    side: Mapped[str] = mapped_column(String(4))  # buy|sell
    purpose: Mapped[str] = mapped_column(String(24))
    notional: Mapped[float | None] = mapped_column(Float, nullable=True)  # buys: book currency
    qty: Mapped[float | None] = mapped_column(Float, nullable=True)  # sells: None = whole position
    reduce_only: Mapped[bool] = mapped_column(Boolean, default=False)
    decision_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    conditions: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    # pending|claimed|filled|rejected|expired|cancelled
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    risk: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    trigger: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_checked_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    processed_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class PaperFill(Base):
    __tablename__ = "paper_fills"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(Integer, unique=True)  # exactly one fill per order
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    symbol: Mapped[str] = mapped_column(String(48))
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    notional: Mapped[float] = mapped_column(Float)
    fee: Mapped[float] = mapped_column(Float)
    fee_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    slippage_bps: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    price_source: Mapped[str] = mapped_column(String(32))
    quote_ts: Mapped[float] = mapped_column(Float)  # when the price we filled at was observed
    reference_mid: Mapped[float | None] = mapped_column(Float, nullable=True)
    decision_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    # open = adds to a position (a buy of a long, a short sale), close = reduces one. Rows written before
    # short selling existed are backfilled from the side (buy = open, sell = close).
    effect: Mapped[str | None] = mapped_column(String(8), nullable=True)


class BorrowCharge(Base):
    """Cost of borrowing what a paper book holds short, charged by the ledger once per period."""

    __tablename__ = "borrow_charges"
    __table_args__ = (UniqueConstraint("book_id", "symbol", "period_end", name="uq_borrow_period"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    symbol: Mapped[str] = mapped_column(String(48))
    period_start: Mapped[float] = mapped_column(Float)
    period_end: Mapped[float] = mapped_column(Float)
    qty: Mapped[float] = mapped_column(Float)  # held short (positive number)
    mark: Mapped[float] = mapped_column(Float)
    rate_bps_year: Mapped[float] = mapped_column(Float)
    amount: Mapped[float] = mapped_column(Float)
    ts: Mapped[float] = mapped_column(Float, index=True)
    finding_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # the Lab finding holding it short


class ProtectiveOrder(Base):
    """Stop / target / time exits for trading positions. Persist across outages."""

    __tablename__ = "protective_orders"
    __table_args__ = (UniqueConstraint("entry_fill_id", "kind", name="uq_protect_fill_kind"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    symbol: Mapped[str] = mapped_column(String(48))
    kind: Mapped[str] = mapped_column(String(8))  # stop|target|time
    trigger_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_fill_id: Mapped[int] = mapped_column(Integer)
    decision_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="active", index=True)
    # active|triggered|cancelled|done
    created_at: Mapped[float] = mapped_column(Float)
    triggered_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    observed_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    observed_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Decision(Base):
    __tablename__ = "decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(160), unique=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    symbol: Mapped[str | None] = mapped_column(String(48), nullable=True)
    kind: Mapped[str] = mapped_column(String(24))  # trade_entry|scheduled_purchase|rebalance
    trigger: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="queued", index=True)
    # queued|running|decided|executed|skipped|deferred|expired|failed
    action: Mapped[str | None] = mapped_column(String(16), nullable=True)
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    final: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    degraded: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    evidence_cutoff_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    forecast_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[float] = mapped_column(Float, index=True)
    decided_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class AgentStep(Base):
    __tablename__ = "agent_steps"
    __table_args__ = (UniqueConstraint("decision_id", "role", "seq", name="uq_agent_step"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(16))
    seq: Mapped[int] = mapped_column(Integer, default=0)  # 1 = escalated re-run
    status: Mapped[str] = mapped_column(String(12))  # ok|fallback|skipped|failed
    used_llm: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str | None] = mapped_column(String(24), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effort: Mapped[str | None] = mapped_column(String(8), nullable=True)
    fallback: Mapped[str | None] = mapped_column(String(120), nullable=True)
    input: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    evidence_refs: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    search_calls: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[float] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class LLMUsage(Base):
    """Spend ledger. A call first *reserves* its worst-case cost, then settles to actual usage."""

    __tablename__ = "llm_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reservation_key: Mapped[str] = mapped_column(String(160), unique=True)
    decision_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    role: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(24))
    model: Mapped[str] = mapped_column(String(64))
    effort: Mapped[str | None] = mapped_column(String(8), nullable=True)
    status: Mapped[str] = mapped_column(String(10))  # reserved|settled|released
    est_cost_usd: Mapped[float] = mapped_column(Float)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    search_calls: Mapped[int] = mapped_column(Integer, default=0)
    day: Mapped[str] = mapped_column(String(10), index=True)
    month: Mapped[str] = mapped_column(String(7), index=True)
    ts: Mapped[float] = mapped_column(Float)


class BudgetLock(Base):
    """One row; bumping it inside a transaction serialises budget reservations across processes."""

    __tablename__ = "budget_lock"
    key: Mapped[str] = mapped_column(String(16), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, default=0)


class EvidenceCache(Base):
    __tablename__ = "evidence_cache"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    symbol: Mapped[str | None] = mapped_column(String(48), nullable=True)
    fetched_at: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float] = mapped_column(Float)
    provider: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)


class Job(Base):
    """Persisted work queue with leases. A crashed worker's lease expires and the job is retried;
    every job is idempotent through its unique `key` and the idempotency keys of what it creates."""

    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    key: Mapped[str] = mapped_column(String(160), unique=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="queued", index=True)
    # queued|running|done|failed|dead
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    run_after: Mapped[float] = mapped_column(Float)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)


class Forecast(Base):
    __tablename__ = "forecasts"
    __table_args__ = (
        UniqueConstraint(
            "symbol", "interval_min", "cutoff_ts", "horizon_steps", "model_id", "model_revision",
            name="uq_forecast_key",
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(48), index=True)
    interval_min: Mapped[int] = mapped_column(Integer)
    cutoff_ts: Mapped[float] = mapped_column(Float)  # close time of the last observed candle
    horizon_steps: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10))  # ok|failed
    model_id: Mapped[str] = mapped_column(String(64))
    model_revision: Mapped[str] = mapped_column(String(64))
    tokenizer_id: Mapped[str] = mapped_column(String(64))
    tokenizer_revision: Mapped[str] = mapped_column(String(64))
    code_revision: Mapped[str] = mapped_column(String(64))
    context_len: Mapped[int] = mapped_column(Integer)
    sample_count: Mapped[int] = mapped_column(Integer)
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    last_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    path: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)  # [[ts, mean, lo, hi], ...]
    range_method: Mapped[str | None] = mapped_column(String(200), nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    generated_at: Mapped[float] = mapped_column(Float)


class BookSnapshot(Base):
    __tablename__ = "book_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    book_id: Mapped[str] = mapped_column(String(24), index=True)
    equity: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    positions_value: Mapped[float] = mapped_column(Float)
    net_contributed: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float)
    unrealized_pnl: Mapped[float] = mapped_column(Float)
    open_risk: Mapped[float] = mapped_column(Float, default=0.0)
    stale_marks: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------- smart money (public disclosures)
# Written only by the read-only "smartmoney" data service. Every row is keyed on when it became
# PUBLIC (report filed), never on when the trade happened, so nothing downstream can look ahead.
class DisclosureReport(Base):
    """One politician's periodic transaction report and what reading it gave."""

    __tablename__ = "disclosure_reports"
    __table_args__ = (UniqueConstraint("source", "report_id", name="uq_disclosure_report"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(12))  # house | senate
    report_id: Mapped[str] = mapped_column(String(48))
    member: Mapped[str] = mapped_column(String(80))
    district: Mapped[str | None] = mapped_column(String(12), nullable=True)
    filed_on: Mapped[str] = mapped_column(String(10), index=True)
    status: Mapped[str] = mapped_column(String(16))  # parsed | no_trades | unreadable | missing | failed
    trades: Mapped[int] = mapped_column(Integer, default=0)
    fetched_at: Mapped[float] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)


class PoliticianTrade(Base):
    __tablename__ = "politician_trades"
    __table_args__ = (UniqueConstraint("source", "report_id", "row", name="uq_politician_trade"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(12))
    report_id: Mapped[str] = mapped_column(String(48))
    row: Mapped[int] = mapped_column(Integer)
    member: Mapped[str] = mapped_column(String(80))
    symbol: Mapped[str] = mapped_column(String(32), index=True)  # "US:NVDA"
    asset_type: Mapped[str] = mapped_column(String(4))  # ST stock, EF ETF, OP option, ...
    action: Mapped[str] = mapped_column(String(10))  # buy | sell | exchange
    option: Mapped[str | None] = mapped_column(String(4), nullable=True)  # call | put
    owner: Mapped[str | None] = mapped_column(String(4), nullable=True)  # SP spouse, JT joint, DC child
    traded_on: Mapped[str] = mapped_column(String(10))
    disclosed_on: Mapped[str] = mapped_column(String(10), index=True)  # report filing date
    amount_min: Mapped[float] = mapped_column(Float)
    amount_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    detected_at: Mapped[float] = mapped_column(Float)


class InstitutionFiling(Base):
    __tablename__ = "institution_filings"
    accession: Mapped[str] = mapped_column(String(25), primary_key=True)
    cik: Mapped[str] = mapped_column(String(10), index=True)
    filer: Mapped[str] = mapped_column(String(80))
    period: Mapped[str] = mapped_column(String(10))  # quarter end
    filed_on: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(12))  # stored | failed
    positions: Mapped[int] = mapped_column(Integer, default=0)  # mapped to tickers and stored
    fetched_at: Mapped[float] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)


class InstitutionHolding(Base):
    __tablename__ = "institution_holdings"
    __table_args__ = (UniqueConstraint("accession", "symbol", name="uq_institution_holding"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    accession: Mapped[str] = mapped_column(String(25), index=True)
    cik: Mapped[str] = mapped_column(String(10), index=True)
    period: Mapped[str] = mapped_column(String(10))
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    shares: Mapped[float] = mapped_column(Float)
    value_usd: Mapped[float] = mapped_column(Float)


class SmartSignal(Base):
    """Per symbol: who has been buying or selling, from public disclosures. score in [-1, 1]."""

    __tablename__ = "smart_signals"
    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    score: Mapped[float] = mapped_column(Float)
    pol_buyers: Mapped[int] = mapped_column(Integer, default=0)
    pol_sellers: Mapped[int] = mapped_column(Integer, default=0)
    inst_adds: Mapped[float] = mapped_column(Float, default=0.0)  # weighted by institution
    inst_cuts: Mapped[float] = mapped_column(Float, default=0.0)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    as_of: Mapped[str] = mapped_column(String(10))  # newest disclosure counted
    updated_at: Mapped[float] = mapped_column(Float)


class LabTrial(Base):
    """Every scheduled Strategy Lab run, so the gate can count how many families were tried (the multiple-testing
    bar in lab/gate.py). Written only by the research service."""

    __tablename__ = "lab_trials"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    family: Mapped[str] = mapped_column(String(64), index=True)  # tool:market:hash of the symbol set
    tool: Mapped[str] = mapped_column(String(16))
    market: Mapped[str] = mapped_column(String(8))
    symbols: Mapped[list[str]] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(String(12), default="scheduled")
    last_bar_ts: Mapped[float] = mapped_column(Float)  # the last daily bar the run saw
    bars: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(24))
    robust_via: Mapped[str | None] = mapped_column(String(16), nullable=True)
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    dsr: Mapped[float | None] = mapped_column(Float, nullable=True)
    holdout_sharpe: Mapped[float | None] = mapped_column(Float, nullable=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    finding_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, index=True)


class LabFinding(Base):
    """A Lab result on its way to (or through) paper trading: candidate -> confirmed or expired on bars the Lab
    never saw, then (later phases) active and possibly demoted. The settings are frozen at creation."""

    __tablename__ = "lab_findings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(96), unique=True)  # family + last bar seen: replays are no-ops
    family: Mapped[str] = mapped_column(String(64), index=True)
    trial_id: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(16))
    market: Mapped[str] = mapped_column(String(8))
    symbols: Mapped[list[str]] = mapped_column(JSON)
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    params_hash: Mapped[str] = mapped_column(String(16))
    t0: Mapped[float] = mapped_column(Float)  # the last daily bar the Lab saw; evidence starts after it
    state: Mapped[str] = mapped_column(String(12), index=True)  # candidate|confirmed|expired|active|demoted|retired
    checks: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # checkpoint (bars) -> gate.check()
    wf_max_drawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    bad_reruns: Mapped[int] = mapped_column(Integer, default=0)  # scheduled re-runs in a row judged over/underfit
    sleeve_mult: Mapped[float] = mapped_column(Float, default=0.0)  # share of its slot in use, 0..1
    live: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)
    confirmed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    ended_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    ended_bar_ts: Mapped[float | None] = mapped_column(Float, nullable=True)  # for the 90-bar lock-out
    # pairs findings: the pairs that passed the gate, frozen when it was confirmed (modes/lab_sleeve.pair_of)
    pairs: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)


class LabPosition(Base):
    """Which Lab finding owns a symbol in a lab book (one owner at a time). Written only by the ledger, in the
    same transaction as the fill."""

    __tablename__ = "lab_positions"
    book_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)
    finding_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # None once closed
    opened_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    closed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_stop_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_finding_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


class LabFill(Base):
    """Every fill in a lab book, attributed to the finding that owned the symbol (stops and closes included).
    Written only by the ledger, in the fill transaction."""

    __tablename__ = "lab_fills"
    fill_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    finding_id: Mapped[int] = mapped_column(Integer, index=True)
    book_id: Mapped[str] = mapped_column(String(24))
    symbol: Mapped[str] = mapped_column(String(48))
    ts: Mapped[float] = mapped_column(Float, index=True)


class LabMark(Base):
    """A finding's live result at each daily close: the evidence for ramping up and for demotion. Written by
    the research service from ledger fills and closing prices, never from a re-simulation."""

    __tablename__ = "lab_marks"
    __table_args__ = (UniqueConstraint("finding_id", "bar_ts", name="uq_lab_mark_bar"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    finding_id: Mapped[int] = mapped_column(Integer, index=True)
    bar_ts: Mapped[float] = mapped_column(Float)
    pnl: Mapped[float] = mapped_column(Float)  # realized + unrealized since the finding started trading
    capital: Mapped[float] = mapped_column(Float)  # what it was allowed to invest that day
    ret: Mapped[float] = mapped_column(Float)  # change in pnl over capital since the previous mark
    created_at: Mapped[float] = mapped_column(Float)


class LabModeRequest(Base):
    """Whether confirmed Lab findings may trade in a market: auto (default when no row) or off. Newest wins.
    Requested by the API; the ledger and the research service read it."""

    __tablename__ = "lab_mode_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    mode: Mapped[str] = mapped_column(String(8))
    requested_by: Mapped[str] = mapped_column(String(16))
    requested_at: Mapped[float] = mapped_column(Float)


class FundConfig(Base):
    """The owner's fund settings per market (fund/config.py). Append-only; the newest version is active and no
    row means automatic. Written by the API; read by the ledger."""

    __tablename__ = "fund_configs"
    __table_args__ = (UniqueConstraint("market", "version"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    market: Mapped[str] = mapped_column(String(8), index=True)
    version: Mapped[int] = mapped_column(Integer)
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    config_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float)
    created_by: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)


class FundState(Base):
    """The fund layer's running state per market. Written only by the ledger (risk/fund_ledger.py)."""

    __tablename__ = "fund_state"
    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    risk_mult: Mapped[float] = mapped_column(Float, default=1.0)  # <= 1, on new trading and Lab entries
    brake_level: Mapped[int] = mapped_column(Integer, default=0)
    brake_changed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    peak_nav: Mapped[float] = mapped_column(Float, default=0.0)
    last_net_contributed: Mapped[float] = mapped_column(Float, default=0.0)
    prior_trading_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_eval_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_brake_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


class MigrationReport(Base):
    __tablename__ = "migration_reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24))  # pending_assignment|assigned|empty
    before: Mapped[dict[str, Any]] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    reconciled: Mapped[bool] = mapped_column(Boolean, default=False)
    difference: Mapped[float | None] = mapped_column(Float, nullable=True)
    assigned_book: Mapped[str | None] = mapped_column(String(24), nullable=True)


# Tables a restricted agent/orchestrator DB role may write to (PostgreSQL grants).
# The desk writes decisions, its own audit rows, cache, jobs, forecasts, and *pending* orders.
# Balances, positions, fills and protective orders are never writable by this role.
# ---------------------------------------------------------------- real money: read-only projection
# Real-money state lives in the separate executor's private journal (src/trading_ai/live, docs/LIVE_TRADING_DESIGN.md).
# These tables are only a copy the executor publishes for the dashboard. Nothing reads them to decide a trade, and
# the dashboard's requests can only stop real-money trading (live_halt_requests) or, with a one-time sell code that
# only the executor can verify, sell one live book (live_sell_requests). Nothing here can start or grow it.
class LiveViewStatus(Base):
    __tablename__ = "live_view_status"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # always 1
    seen_at: Mapped[float] = mapped_column(Float)
    image_commit: Mapped[str] = mapped_column(String(64))
    limits_hash: Mapped[str] = mapped_column(String(64))
    max_supported_stage: Mapped[str] = mapped_column(String(16))


class LiveViewBook(Base):
    __tablename__ = "live_view_books"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # "live:trading:crypto"
    market: Mapped[str] = mapped_column(String(8))
    source_book: Mapped[str] = mapped_column(String(24))
    currency: Mapped[str] = mapped_column(String(3))
    stage: Mapped[str] = mapped_column(String(16))  # off|shadow|approve|autonomous
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    halted_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    caps: Mapped[dict[str, Any]] = mapped_column(JSON)
    usage: Mapped[dict[str, Any]] = mapped_column(JSON)
    positions: Mapped[list[Any]] = mapped_column(JSON)
    readiness: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # Selling from the dashboard: code set, locked, tries left, the latest sale. Never a code or a secret.
    sell: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


class LiveViewOrder(Base):
    __tablename__ = "live_view_orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # the journal's proposal id
    book: Mapped[str] = mapped_column(String(32), index=True)
    symbol: Mapped[str] = mapped_column(String(48))
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[float] = mapped_column(Float)
    notional: Mapped[float] = mapped_column(Float)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    state: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, index=True)


class LiveHaltRequest(Base):
    """Written by the dashboard's Halt button; applied by the executor. Resuming is a command on the server only."""

    __tablename__ = "live_halt_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(32))  # "all" or a live book id
    requested_by: Mapped[str] = mapped_column(String(16))
    requested_at: Mapped[float] = mapped_column(Float, index=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|applied|rejected
    applied_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class LiveSellRequest(Base):
    """Written by the dashboard's real-money Sell all / Remove; verified and applied by the executor only.

    It sells nothing unless `code` is the current one-time code of that book's sell secret, which only the executor
    holds (docs/LIVE_TRADING_DESIGN.md, section 5.6). The executor blanks `code` once the row is processed."""

    __tablename__ = "live_sell_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_key: Mapped[str] = mapped_column(String(36), unique=True)  # client UUID: a resend sells nothing more
    book: Mapped[str] = mapped_column(String(32))  # a live book id
    action: Mapped[str] = mapped_column(String(12))  # sell_all|remove
    code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    requested_by: Mapped[str] = mapped_column(String(16))
    requested_at: Mapped[float] = mapped_column(Float, index=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|accepted|rejected|expired
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    applied_at: Mapped[float | None] = mapped_column(Float, nullable=True)


LIVE_VIEW_TABLES = ("live_view_status", "live_view_books", "live_view_orders", "live_halt_requests")
LIVE_SELL_TABLES = ("live_sell_requests",)


class UserGoal(Base):
    """The owner's monthly target (dashboard: Home > Goal). User data: an update never resets it.

    Shown and tracked only. Nothing that sizes, gates or approves a trade reads this table (tests/test_safety.py):
    a goal can never make the app take more risk."""

    __tablename__ = "user_goal"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # always 1
    currency: Mapped[str] = mapped_column(String(3))
    items: Mapped[list[Any]] = mapped_column(JSON)  # [{"name", "amount"}]; their sum is the least the goal can be
    monthly: Mapped[float] = mapped_column(Float)  # the base amount (the items' sum, or one amount)
    raise_on: Mapped[bool] = mapped_column(Boolean, default=False)
    raise_step: Mapped[float] = mapped_column(Float, default=0.10)
    since: Mapped[str] = mapped_column(String(7))  # "YYYY-MM": the first month the goal counts
    updated_at: Mapped[float] = mapped_column(Float)


class ScanTally(Base):
    """What the trading scan saw, per book and UTC day, for the dashboard's "Why no trades?" panel.

    Each price bar is counted once per outcome (a scan repeats every few seconds on the same bar); a book-level
    block is counted once per bar period. Written by the desk scheduler; read-only everywhere else."""

    __tablename__ = "scan_tally"
    book_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)  # YYYY-MM-DD (UTC)
    counts: Mapped[dict[str, Any]] = mapped_column(JSON)  # {"no_setup": n, "stale": n, "blocked_breaker": n, ...}
    first_ts: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)


GOAL_TABLES = ("user_goal", "scan_tally")


AGENT_WRITABLE_TABLES = (
    "order_intents",
    "agent_runs",
    "agent_status",
    "evaluations",
    "strategy_versions",
    "strategy_events",
    "incidents",
    "heartbeats",
    "decisions",
    "agent_steps",
    "llm_usage",
    "budget_lock",
    "evidence_cache",
    "jobs",
    "forecasts",
    "paper_orders",
    "scan_tally",
)
# Everything else (risk_decisions, fills, positions, account, portfolio_snapshots,
# system_state, candles, market_snapshots) is read-only for that role.

"""The executor's private journal: the only store of real-money state (orders, positions, cap use, halts, cursors).

SQLite on a volume only the executor container mounts, WAL mode with synchronous=FULL. The main database is treated as
untrusted input, so nothing here can be reset or forged from it. Money is Decimal, stored as text.

Phase 1 holds *shadow* state only: what would have been ordered, and the simulated positions that result.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path
from typing import IO, Any

SCHEMA_VERSION = 2  # 2: sell requests, used code steps, wrong-code count, sales
ZERO = Decimal(0)
IDENTITY_TOLERANCE = Decimal("0.000001")

# Terminal states a proposal can end in during Phase 1. Later phases add the sent-order states.
PROPOSAL_STATES = ("shadow_logged", "rejected_by_gate", "skipped_too_small", "stale", "not_mirrored")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cursors (
    source_book TEXT PRIMARY KEY, last_fill_id INTEGER NOT NULL, started_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS shadow_books (
    book TEXT PRIMARY KEY, allocated TEXT NOT NULL, cash TEXT NOT NULL, realized TEXT NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS shadow_positions (
    book TEXT NOT NULL, symbol TEXT NOT NULL, qty TEXT NOT NULL, cost TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (book, symbol));
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cid TEXT NOT NULL UNIQUE,
    book TEXT NOT NULL, source_fill_id INTEGER, leg TEXT NOT NULL,
    symbol TEXT NOT NULL, side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    qty TEXT NOT NULL, notional TEXT NOT NULL, limit_price TEXT, ref_price TEXT, realized TEXT,
    state TEXT NOT NULL, reason TEXT, stage TEXT NOT NULL,
    limits_hash TEXT NOT NULL, image_commit TEXT NOT NULL,
    created_at REAL NOT NULL, day TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_proposals_book_day ON proposals (book, day);
CREATE TABLE IF NOT EXISTS halts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL, source_ref TEXT UNIQUE,
    suspends_level_check INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, cleared_at REAL, cleared_by TEXT);
CREATE TABLE IF NOT EXISTS kept_positions (
    book TEXT NOT NULL, symbol TEXT NOT NULL, qty TEXT NOT NULL, reason TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (book, symbol));
CREATE TABLE IF NOT EXISTS sell_requests (
    request_key TEXT PRIMARY KEY, book TEXT NOT NULL, action TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('accepted', 'rejected', 'expired')), reason TEXT, step INTEGER,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sell_steps (book TEXT PRIMARY KEY, last_step INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sell_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sale_key TEXT NOT NULL UNIQUE, book TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('sell_all', 'remove', 'flatten')), source TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('selling', 'sold', 'partly_sold')),
    started_at REAL NOT NULL, deadline REAL NOT NULL, finished_at REAL, sold TEXT NOT NULL DEFAULT '[]',
    unsold TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS ix_sales_book ON sales (book, id);
"""
SELL_FAILURE_WINDOW_S = 24 * 3600
SELL_MAX_FAILURES = 5


class JournalError(RuntimeError):
    pass


@dataclass(frozen=True)
class Proposal:
    cid: str
    book: str
    source_fill_id: int | None
    leg: str
    symbol: str
    side: str
    qty: Decimal
    notional: Decimal  # at the reference price
    limit_price: Decimal | None
    ref_price: Decimal | None
    state: str
    reason: str | None
    stage: str
    limits_hash: str
    image_commit: str
    created_at: float
    day: str


@dataclass(frozen=True)
class Halt:
    id: int
    scope: str
    reason: str
    source: str
    suspends_level_check: bool
    created_at: float


def _d(v: Any) -> Decimal:
    return Decimal(str(v)) if v is not None else ZERO


class Journal:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=30.0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(_SCHEMA)
        with self.tx():
            row = self.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                self.db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(row["value"]) > SCHEMA_VERSION:  # an older executor never misreads a newer journal
                raise JournalError(f"journal schema {row['value']} is newer than this executor ({SCHEMA_VERSION})")
            elif int(row["value"]) < SCHEMA_VERSION:  # new tables only (CREATE IF NOT EXISTS above)
                self.db.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),))

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # ------------------------------------------------------------ cursors over the paper fills a live book copies
    def cursor(self, source_book: str) -> int | None:
        row = self.db.execute("SELECT last_fill_id FROM cursors WHERE source_book = ?", (source_book,)).fetchone()
        return int(row["last_fill_id"]) if row else None

    def start_cursor(self, source_book: str, last_fill_id: int, now: float) -> None:
        """First time a book is copied: start after the newest existing paper fill, so history is never replayed."""
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO cursors (source_book, last_fill_id, started_at) VALUES (?, ?, ?)",
                      (source_book, int(last_fill_id), now))

    def _advance(self, c: sqlite3.Connection, source_book: str, fill_id: int) -> None:
        c.execute("UPDATE cursors SET last_fill_id = MAX(last_fill_id, ?) WHERE source_book = ?", (fill_id, source_book))

    # ------------------------------------------------------------ shadow money
    def ensure_shadow_book(self, book: str, allocated: Decimal, now: float) -> None:
        """Shadow capital follows the limits file's max_allocated; a change is booked as an allocation adjustment."""
        with self.tx() as c:
            row = c.execute("SELECT allocated, cash FROM shadow_books WHERE book = ?", (book,)).fetchone()
            if row is None:
                c.execute("INSERT INTO shadow_books (book, allocated, cash, realized, created_at, updated_at) "
                          "VALUES (?, ?, ?, '0', ?, ?)", (book, str(allocated), str(allocated), now, now))
            elif _d(row["allocated"]) != allocated:
                diff = allocated - _d(row["allocated"])
                c.execute("UPDATE shadow_books SET allocated = ?, cash = ?, updated_at = ? WHERE book = ?",
                          (str(allocated), str(_d(row["cash"]) + diff), now, book))
            self._check_identity(c, book)

    def shadow_book(self, book: str) -> dict[str, Decimal] | None:
        row = self.db.execute("SELECT allocated, cash, realized FROM shadow_books WHERE book = ?", (book,)).fetchone()
        if row is None:
            return None
        return {"allocated": _d(row["allocated"]), "cash": _d(row["cash"]), "realized": _d(row["realized"])}

    def positions(self, book: str) -> dict[str, tuple[Decimal, Decimal]]:
        """symbol -> (qty, total cost)."""
        rows = self.db.execute("SELECT symbol, qty, cost FROM shadow_positions WHERE book = ? AND qty != '0'", (book,))
        return {r["symbol"]: (_d(r["qty"]), _d(r["cost"])) for r in rows if _d(r["qty"]) != 0}

    # ------------------------------------------------------------ holdings the owner keeps
    def keep_all(self, book: str, reason: str, now: float) -> int:
        """Real money is separate from paper: when the owner sells, resets or removes the paper book by hand, the
        real-money copy keeps what it holds. Those holdings are marked kept, so no paper exit or level check sells
        them; only a real-money sale (the dashboard's Sell all with a sell code, or `flatten`) does."""
        held = self.positions(book)
        with self.tx() as c:
            for sym, (qty, _cost) in held.items():
                c.execute("INSERT INTO kept_positions (book, symbol, qty, reason, updated_at) VALUES (?, ?, ?, ?, ?) "
                          "ON CONFLICT (book, symbol) DO UPDATE SET qty = excluded.qty, reason = excluded.reason, "
                          "updated_at = excluded.updated_at", (book, sym, str(qty), reason[:200], now))
        return len(held)

    def kept(self, book: str) -> dict[str, Decimal]:
        """symbol -> quantity kept (never more than is held)."""
        held = self.positions(book)
        out = {}
        for r in self.db.execute("SELECT symbol, qty FROM kept_positions WHERE book = ?", (book,)):
            q = min(_d(r["qty"]), held.get(r["symbol"], (ZERO, ZERO))[0])
            if q > 0:
                out[r["symbol"]] = q
        return out

    def clear_kept(self, book: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM kept_positions WHERE book = ?", (book,))

    def deployed(self, book: str) -> Decimal:
        return sum((cost for _, cost in self.positions(book).values()), ZERO)

    def _check_identity(self, c: sqlite3.Connection, book: str) -> None:
        """cash + sum(cost) == allocated + realized, after every change. A failure rolls the transaction back."""
        row = c.execute("SELECT allocated, cash, realized FROM shadow_books WHERE book = ?", (book,)).fetchone()
        if row is None:
            return
        cost = sum((_d(r["cost"]) for r in c.execute("SELECT cost FROM shadow_positions WHERE book = ?", (book,))),
                   ZERO)
        lhs, rhs = _d(row["cash"]) + cost, _d(row["allocated"]) + _d(row["realized"])
        if abs(lhs - rhs) > IDENTITY_TOLERANCE:
            raise JournalError(f"{book}: identity broken (cash + cost {lhs} != allocated + realized {rhs})")

    # ------------------------------------------------------------ proposals
    def record(self, p: Proposal, source_book: str | None = None) -> bool:
        """Store one proposal (and advance the cursor) in one transaction. The client order id is unique, so the
        same paper fill can never produce two. Returns False when it was already recorded."""
        if p.state not in PROPOSAL_STATES:
            raise JournalError(f"unknown proposal state {p.state}")
        with localcontext() as ctx, self.tx() as c:
            ctx.prec = 40
            realized: Decimal | None = None
            exists = c.execute("SELECT 1 FROM proposals WHERE cid = ?", (p.cid,)).fetchone()
            if not exists and p.state == "shadow_logged":
                realized = self._apply_shadow(c, p)
            if not exists:
                c.execute(
                    "INSERT INTO proposals (cid, book, source_fill_id, leg, symbol, side, qty, notional, limit_price, "
                    "ref_price, realized, state, reason, stage, limits_hash, image_commit, created_at, day) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (p.cid, p.book, p.source_fill_id, p.leg, p.symbol, p.side, str(p.qty), str(p.notional),
                     None if p.limit_price is None else str(p.limit_price),
                     None if p.ref_price is None else str(p.ref_price),
                     None if realized is None else str(realized), p.state, (p.reason or "")[:300] or None, p.stage,
                     p.limits_hash, p.image_commit, p.created_at, p.day))
            if source_book is not None and p.source_fill_id is not None:
                self._advance(c, source_book, p.source_fill_id)
            self._check_identity(c, p.book)
        return not exists

    def advance(self, source_book: str, fill_id: int) -> None:
        with self.tx() as c:
            self._advance(c, source_book, fill_id)

    def _apply_shadow(self, c: sqlite3.Connection, p: Proposal) -> Decimal | None:
        if p.ref_price is None or p.qty <= 0:
            raise JournalError("a shadow fill needs a price and a positive quantity")
        sb = c.execute("SELECT cash, realized FROM shadow_books WHERE book = ?", (p.book,)).fetchone()
        if sb is None:
            raise JournalError(f"{p.book}: no shadow book")
        row = c.execute("SELECT qty, cost FROM shadow_positions WHERE book = ? AND symbol = ?",
                        (p.book, p.symbol)).fetchone()
        qty, cost = (_d(row["qty"]), _d(row["cost"])) if row else (ZERO, ZERO)
        value = p.qty * p.ref_price
        cash, realized_total = _d(sb["cash"]), _d(sb["realized"])
        realized: Decimal | None = None
        if p.side == "buy":
            if value > cash + IDENTITY_TOLERANCE:
                raise JournalError(f"{p.book}: shadow buy of {value} exceeds cash {cash}")
            qty, cost, cash = qty + p.qty, cost + value, cash - value
        else:
            if p.qty > qty:
                raise JournalError(f"{p.book}: shadow sell of {p.qty} {p.symbol} exceeds the {qty} held")
            removed = cost if p.qty == qty else cost * p.qty / qty
            realized = value - removed
            qty, cost, cash, realized_total = qty - p.qty, cost - removed, cash + value, realized_total + realized
        c.execute("INSERT INTO shadow_positions (book, symbol, qty, cost, updated_at) VALUES (?, ?, ?, ?, ?) "
                  "ON CONFLICT (book, symbol) DO UPDATE SET qty = excluded.qty, cost = excluded.cost, "
                  "updated_at = excluded.updated_at", (p.book, p.symbol, str(qty), str(cost), p.created_at))
        c.execute("UPDATE shadow_books SET cash = ?, realized = ?, updated_at = ? WHERE book = ?",
                  (str(cash), str(realized_total), p.created_at, p.book))
        return realized

    def usage(self, book: str, day: str) -> dict[str, Any]:
        rows = list(self.db.execute(
            "SELECT side, notional, realized FROM proposals WHERE book = ? AND day = ? AND state = 'shadow_logged'",
            (book, day)))
        return {
            "orders_today": len(rows),
            "buy_notional_today": sum((_d(r["notional"]) for r in rows if r["side"] == "buy"), ZERO),
            "realized_today": sum((_d(r["realized"]) for r in rows if r["realized"] is not None), ZERO),
        }

    def consecutive_losses(self, book: str) -> int:
        n = 0
        for r in self.db.execute("SELECT realized FROM proposals WHERE book = ? AND state = 'shadow_logged' "
                                 "AND realized IS NOT NULL ORDER BY id DESC", (book,)):
            if _d(r["realized"]) < 0:
                n += 1
            else:
                break
        return n

    def proposal_stats(self, book: str) -> dict[str, Any]:
        row = self.db.execute("SELECT COUNT(*) AS n, MIN(created_at) AS first FROM proposals "
                              "WHERE book = ? AND state = 'shadow_logged'", (book,)).fetchone()
        return {"shadow_orders": int(row["n"]), "first_shadow_at": row["first"]}

    def recent(self, limit: int = 50) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT ?", (limit,)))

    # ------------------------------------------------------------ selling with a one-time code (section 5.6)
    def sell_request(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM sell_requests WHERE request_key = ?", (key,)).fetchone()

    def last_sell_step(self, book: str) -> int | None:
        row = self.db.execute("SELECT last_step FROM sell_steps WHERE book = ?", (book,)).fetchone()
        return None if row is None else int(row["last_step"])

    def start_sell_steps(self, book: str, step: int) -> None:
        """A new secret starts a new sequence of codes (`set-sell-code`); the step typed to confirm it is used."""
        with self.tx() as c:
            c.execute("INSERT INTO sell_steps (book, last_step) VALUES (?, ?) ON CONFLICT (book) "
                      "DO UPDATE SET last_step = excluded.last_step", (book, step))

    def note_sell_outcome(self, key: str, book: str, action: str, outcome: str, reason: str | None,
                          now: float) -> None:
        """A refused or expired request: kept so that the same request key is answered the same way forever."""
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO sell_requests (request_key, book, action, outcome, reason, step, "
                      "created_at) VALUES (?, ?, ?, ?, ?, NULL, ?)",
                      (key, book, action, outcome, (reason or "")[:200] or None, now))

    def wrong_code(self, key: str, book: str, action: str, now: float) -> tuple[int, bool]:
        """Count a wrong code (across all books). Returns (tries left, whether this one locked dashboard selling)."""
        with self.tx() as c:
            c.execute("INSERT INTO sell_failures (book, created_at) VALUES (?, ?)", (book, now))
            n = int(c.execute("SELECT COUNT(*) FROM sell_failures WHERE created_at > ?",
                              (now - SELL_FAILURE_WINDOW_S,)).fetchone()[0])
            left = max(0, SELL_MAX_FAILURES - n)
            reason = "wrong code" if left else "wrong code; dashboard selling is now locked"
            c.execute("INSERT OR IGNORE INTO sell_requests (request_key, book, action, outcome, reason, step, "
                      "created_at) VALUES (?, ?, ?, 'rejected', ?, NULL, ?)", (key, book, action, reason, now))
            newly = left == 0 and c.execute("SELECT 1 FROM meta WHERE key = 'sell_locked'").fetchone() is None
            if left == 0:
                c.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('sell_locked', ?)", (repr(now),))
        return left, newly

    def sell_tries_left(self, now: float) -> int:
        n = int(self.db.execute("SELECT COUNT(*) FROM sell_failures WHERE created_at > ?",
                                (now - SELL_FAILURE_WINDOW_S,)).fetchone()[0])
        return max(0, SELL_MAX_FAILURES - n)

    def sell_locked(self) -> bool:
        return self.db.execute("SELECT 1 FROM meta WHERE key = 'sell_locked'").fetchone() is not None

    def unlock_sell(self) -> bool:
        """`unlock-sell`, typed on the server: lifts the lock and forgets the wrong codes."""
        with self.tx() as c:
            cur = c.execute("DELETE FROM meta WHERE key = 'sell_locked'")
            c.execute("DELETE FROM sell_failures")
            return cur.rowcount > 0

    def accept_sale(self, key: str, book: str, action: str, step: int | None, source: str, deadline: float,
                    now: float) -> bool:
        """A verified request: remember its key and code step and open the sale, in one transaction. A step is used
        once, and only a step newer than the last one used for the book counts (a replayed code sells nothing).
        Returns False when this key already opened a sale."""
        with self.tx() as c:
            if c.execute("SELECT 1 FROM sales WHERE sale_key = ?", (key,)).fetchone():
                return False
            if step is not None:
                row = c.execute("SELECT last_step FROM sell_steps WHERE book = ?", (book,)).fetchone()
                if row is not None and int(row["last_step"]) >= step:
                    raise JournalError("this code was already used")
                c.execute("INSERT INTO sell_steps (book, last_step) VALUES (?, ?) ON CONFLICT (book) "
                          "DO UPDATE SET last_step = excluded.last_step", (book, step))
                c.execute("INSERT INTO sell_requests (request_key, book, action, outcome, reason, step, created_at) "
                          "VALUES (?, ?, ?, 'accepted', NULL, ?, ?)", (key, book, action, step, now))
            c.execute("INSERT INTO sales (sale_key, book, action, source, state, started_at, deadline) "
                      "VALUES (?, ?, ?, ?, 'selling', ?, ?)", (key, book, action, source, now, deadline))
        return True

    def open_sales(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM sales WHERE state = 'selling' ORDER BY id"))

    def sale_progress(self, sale_id: int, sold: list[str], unsold: list[str], state: str, now: float) -> None:
        """Record what a sale has sold so far; a finished sale (sold or partly_sold) is final. A complete sale also
        ends the kept list: nothing is left to keep."""
        if state not in ("selling", "sold", "partly_sold"):
            raise JournalError(f"unknown sale state {state}")
        with self.tx() as c:
            c.execute("UPDATE sales SET state = ?, finished_at = ?, sold = ?, unsold = ? WHERE id = ? "
                      "AND state = 'selling'", (state, None if state == "selling" else now, json.dumps(sold),
                                                json.dumps(unsold), sale_id))
            if state == "sold":
                row = c.execute("SELECT book FROM sales WHERE id = ?", (sale_id,)).fetchone()
                c.execute("DELETE FROM kept_positions WHERE book = ?", (row["book"],))

    def last_sale(self, book: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM sales WHERE book = ? ORDER BY id DESC LIMIT 1", (book,)).fetchone()

    # ------------------------------------------------------------ halts (only a human command clears one)
    def halt(self, scope: str, reason: str, source: str, now: float, source_ref: str | None = None,
             suspends_level_check: bool = False) -> bool:
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO halts (scope, reason, source, source_ref, suspends_level_check, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", (scope, reason[:300], source, source_ref, int(suspends_level_check), now))
            return cur.rowcount > 0

    def active_halts(self) -> list[Halt]:
        return [Halt(r["id"], r["scope"], r["reason"], r["source"], bool(r["suspends_level_check"]), r["created_at"])
                for r in self.db.execute("SELECT * FROM halts WHERE cleared_at IS NULL ORDER BY id")]

    def halts_for(self, book: str) -> list[Halt]:
        return [h for h in self.active_halts() if h.scope in ("all", book)]

    def clear_halts(self, scope: str, by: str, now: float) -> int:
        """`resume <book>` clears that book's halts; `resume all` clears every halt."""
        with self.tx() as c:
            if scope == "all":
                cur = c.execute("UPDATE halts SET cleared_at = ?, cleared_by = ? WHERE cleared_at IS NULL", (now, by))
            else:
                cur = c.execute("UPDATE halts SET cleared_at = ?, cleared_by = ? WHERE cleared_at IS NULL AND scope = ?",
                                (now, by, scope))
            return cur.rowcount


@contextmanager
def single_instance(path: Path) -> Iterator[IO[str]]:
    """Exactly one executor per journal: an exclusive lock on a file next to it. A second one refuses to start."""
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")  # noqa: SIM115 - held for the life of the process
    try:
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise JournalError(f"another executor holds {lock_path}") from e
        yield fh
    finally:
        fh.close()

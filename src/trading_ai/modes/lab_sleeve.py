"""Sizing rules for the Strategy Lab's paper sleeve (docs/LAB_GATE_EVAL.md, phase B).

A confirmed Lab finding trades in its own book `lab:<market>`: a trading-mode book with no user settings,
funded from (and swept back to) the same market's trading book by the ledger. Keeping it apart means the
desk's stops and exits never touch a Lab holding, and the other way round.

Pure functions and constants only. Both the ledger (which enforces them, whoever wrote an order) and the
research service (which writes the orders) import this module; it imports neither.
"""

from __future__ import annotations

import math
from typing import Any

LAB_PREFIX = "lab:"
SLEEVE_PCT = 0.10  # all Lab findings of a market together: at most this share of trading + lab equity
SLEEVE_SLACK = 0.11  # above this share, new Lab entries are refused and idle cash is swept back
SLOT_MAX_PCT = 0.05  # one finding: at most this share of trading + lab equity
MAX_ACTIVE = 4  # active findings per market
RAMP = (0.25, 0.5, 1.0)  # share of its slot a finding may use: from its first fill, then after 30 and 60 bars
RAMP_BARS = (30, 60)
COOLDOWN_BARS = 5  # after a stop-out, the finding may not buy that symbol again for this many bars
MIN_CHANGE = 0.02  # ignore position changes under this share of the finding's capital (unless closing)
STALE_RESEARCH_BARS = 3  # research silent this long: the ledger closes Lab holdings
TOP_UP_BELOW, SWEEP_ABOVE = 0.90, 1.10
MIN_TRANSFER = 1.0  # smaller funding moves are not worth a ledger row
# Ledger-owned loss cap: when the lab book has lost this share of the market's money (trading + lab) since it
# started, it gets no more money and no new entries until the trading book's halt is reset by hand.
MAX_LAB_LOSS_PCT = 0.03
TRADABLE_TOOLS = ("ma_crossover", "trend_following", "mean_reversion")  # long-only
# Long/short tools that may trade where market_limits.yaml switches `lab_short` on for the market. Stat-arb stays
# research only: many legs re-ranked every few days turn over too much at crypto fees.
LS_TOOLS = ("pairs",)
# Pair trades (both legs of a pair are opened together in one ledger transaction, and closed together).
PAIR_TOLERANCE = 0.05  # the filled long:short money may differ from the frozen hedge ratio by at most this share
PAIR_ASK_TOLERANCE = 0.02  # the ratio the research service asked for, against the frozen hedge ratio
PAIR_EXIT_GRACE_S = 900.0  # a strategy exit waits this long for its partner's price, then exits alone
PAIR_MAX_STOPS = 2  # a pair stopped this many times is dropped (its relationship looks broken)
PAIR_MAX_AGE_BARS = 240  # a pair finding retires this many bars after the Lab's last bar: hedge ratios go stale
ENTRY_SIDES = ("buy", "short")
EXIT_SIDES = ("sell", "cover")
MARKETS = ("crypto", "us")  # markets with a trading book
MODES = ("auto", "off")
DEFAULT_MODE = "auto"
DAY = 86400.0
# calendar seconds per daily bar: crypto trades every day, US stocks about 5 days in 7
BAR_SECONDS = {"crypto": DAY, "us": DAY * 7 / 5}


def lab_book_id(market: str) -> str:
    return f"{LAB_PREFIX}{market}"


def is_lab_book(book_id: str) -> bool:
    return book_id.startswith(LAB_PREFIX)


def trading_book_of(lab_book: str) -> str:
    return "trading:" + lab_book[len(LAB_PREFIX):]


def bars_to_seconds(market: str, bars: float) -> float:
    return bars * BAR_SECONDS.get(market, DAY)


def slot(combined_equity: float, n_active: int) -> float:
    """Money one active finding may hold, before the ramp."""
    if combined_equity <= 0 or n_active <= 0:
        return 0.0
    return min(SLEEVE_PCT * combined_equity / n_active, SLOT_MAX_PCT * combined_equity)


def ramp_clamp(market: str, first_fill_ts: float | None, now: float) -> float:
    """The most of its slot a finding may use, by how long it has been trading. Ledger-owned (fills only)."""
    if first_fill_ts is None:
        return RAMP[0]
    age = now - first_fill_ts
    if age >= bars_to_seconds(market, RAMP_BARS[1]):
        return RAMP[2]
    if age >= bars_to_seconds(market, RAMP_BARS[0]):
        return RAMP[1]
    return RAMP[0]


def effective_mult(sleeve_mult: float, market: str, first_fill_ts: float | None, now: float) -> float:
    m = sleeve_mult if math.isfinite(sleeve_mult) else 0.0
    return max(0.0, min(1.0, m, ramp_clamp(market, first_fill_ts, now)))


def finding_capital(eff_mult: float, slot_value: float, max_gross_pct: float) -> float:
    """What a finding may have invested: its share of the slot, times the book's gross exposure cap (the lab
    book is a trading book, so it never invests more than that share of its equity)."""
    return max(0.0, eff_mult) * max(0.0, slot_value) * max(0.0, min(1.0, max_gross_pct))


def tradable(tool: str, lab_short_enabled: bool) -> bool:
    """May a finding of this tool trade on paper: long-only tools always; pairs only with Lab shorts switched on."""
    return tool in TRADABLE_TOOLS or (tool in LS_TOOLS and lab_short_enabled)


def pair_of(pairs: list[dict[str, Any]] | None, symbol: str) -> dict[str, Any] | None:
    """The frozen pair a symbol belongs to (a symbol is in at most one pair of a finding). A pair is
    {"a", "b", "alpha", "beta", "mu", "sd", "half_life"}: spread = log a - alpha - beta * log b. Buying the spread
    holds a long and b short; selling it, the other way round."""
    for p in pairs or []:
        if symbol in (p.get("a"), p.get("b")):
            return p
    return None


def partner_of(pair: dict[str, Any], symbol: str) -> str:
    return str(pair["b"] if symbol == pair["a"] else pair["a"])


def leg_ratio(pair: dict[str, Any], long_symbol: str) -> float:
    """Long money / short money the hedge ratio asks for, given which symbol is held long."""
    beta = float(pair["beta"])
    return 1.0 / beta if long_symbol == pair["a"] else beta


def parse_order_key(key: str) -> tuple[int, int, str, str] | None:
    """lab:<finding_id>:<bar_ts>:<symbol>:<side> -> (finding_id, bar_ts, symbol, side), side one of buy|sell (a
    long) or short|cover (a pair's short leg). Symbols may contain ':' (US:SPY), so the side is split off the right
    and the ids off the left."""
    if not key.startswith(LAB_PREFIX):
        return None
    rest, _, side = key[len(LAB_PREFIX):].rpartition(":")
    fid, _, rest = rest.partition(":")
    bar, _, symbol = rest.partition(":")
    if side not in ENTRY_SIDES + EXIT_SIDES or not fid.isdigit() or not bar.isdigit() or not symbol:
        return None
    return int(fid), int(bar), symbol, side


def order_key(finding_id: int, bar_ts: float, symbol: str, side: str) -> str:
    return f"{LAB_PREFIX}{finding_id}:{int(bar_ts)}:{symbol}:{side}"

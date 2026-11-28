"""Universe tiers and change events. Pure functions: the discovery input is a list of PairReport objects.

Tiers (design R2.2 / section 4):
  A  active: top pairs by 24 h quote volume among eligible ones, plus open positions and SCOUT candidates. OHLC polled.
  B  scan:   every other eligible pair. Batch ticker polled.
  C  rest:   ineligible or halted pairs, still tracked so their status changes are seen.
Delisted and halted pairs are retained in history (survivorship): they are never dropped from the universe record.
"""

from __future__ import annotations

from dataclasses import dataclass

from trading_ai.marketdata.discovery import PairReport

ACTIVE_TOP_N = 40
MIN_HISTORY_BARS = 600


@dataclass(frozen=True)
class Member:
    pair: str
    altname: str
    status: str
    tier: str  # "A", "B", or "C"
    eligible: bool
    reasons: tuple[str, ...]
    shadow_only: bool  # too little history for strategy use


@dataclass(frozen=True)
class Change:
    pair: str
    kind: str  # "listed", "delisted", "halted", "resumed", "status"
    detail: str


def assign_tiers(
    reports: list[PairReport],
    open_pairs: frozenset[str] = frozenset(),
    candidate_pairs: frozenset[str] = frozenset(),
    history_bars: dict[str, int] | None = None,
) -> list[Member]:
    history_bars = history_bars or {}
    eligible = sorted((r for r in reports if r.eligible), key=lambda r: -(r.quote_volume_24h or 0.0))
    active = {r.pair for r in eligible[:ACTIVE_TOP_N]} | (open_pairs & {r.pair for r in eligible})
    active |= candidate_pairs & {r.pair for r in eligible}
    members: list[Member] = []
    for r in reports:
        if not r.eligible:
            tier = "C"
        elif r.pair in active:
            tier = "A"
        else:
            tier = "B"
        bars = history_bars.get(r.pair, 0)
        members.append(
            Member(
                pair=r.pair,
                altname=r.altname,
                status=r.status,
                tier=tier,
                eligible=r.eligible,
                reasons=r.reasons,
                shadow_only=bars < MIN_HISTORY_BARS,
            )
        )
    return members


def diff_universe(previous: dict[str, str], current: dict[str, str]) -> list[Change]:
    """Status transitions between two snapshots. A pair that disappears is recorded as delisted, never dropped."""
    changes: list[Change] = []
    for pair, status in current.items():
        if pair not in previous:
            changes.append(Change(pair, "listed", status))
        elif previous[pair] != status:
            if status == "online":
                changes.append(Change(pair, "resumed", f"{previous[pair]} -> {status}"))
            elif status in ("halted", "cancel_only", "post_only", "limit_only"):
                changes.append(Change(pair, "halted", f"{previous[pair]} -> {status}"))
            else:
                changes.append(Change(pair, "status", f"{previous[pair]} -> {status}"))
    for pair in previous:
        if pair not in current:
            changes.append(Change(pair, "delisted", f"was {previous[pair]}"))
    return changes


def may_open_new_entry(member: Member) -> tuple[bool, str]:
    """Delisted, halted, ineligible, or too-short-history pairs can never open a new entry."""
    if not member.eligible:
        return False, "not eligible"
    if member.status != "online":
        return False, f"status {member.status}"
    if member.shadow_only:
        return False, "insufficient history (shadow only)"
    return True, "ok"

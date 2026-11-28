"""News metadata from GDELT: parsing, duplicate removal, strict coin matching, and evidence level.

Metadata only (title, URL, domain, language, seen time). Article pages are never fetched.
Headlines are limited evidence: nothing here infers details that the metadata does not contain.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

REPORTED = "reported"
CONFIRMED = "confirmed"
STALE_AFTER_S = 6 * 3600  # 6 hours (design R3.5). Request spacing and 429 pauses live in store/gdelt_limiter.py.

# Coin name, ticker, and the crypto context words that must appear in the same headline.
# A bare ticker never matches (e.g. "ETH" alone, "SOL" alone).
COINS: dict[str, tuple[str, ...]] = {
    "BTC/USD": ("bitcoin",),
    "ETH/USD": ("ethereum",),
    "SOL/USD": ("solana",),
    "XRP/USD": ("xrp", "ripple"),
}
CONTEXT = ("crypto", "token", "coin", "blockchain", "price", "exchange", "trading", "altcoin", "network", "staking")


@dataclass(frozen=True)
class NewsItem:
    url: str
    title: str
    domain: str
    language: str
    seen_utc: float
    coin: str | None  # symbol if matched strictly, else None


def registrable_domain(host: str) -> str:
    """Crude root domain: last two labels (good enough to group syndicated copies)."""
    parts = [p for p in host.lower().strip(".").split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def parse_seendate(value: str) -> float:
    """GDELT seendate looks like 20261109T131500Z. Returns UTC epoch seconds."""
    if not re.fullmatch(r"\d{8}T\d{6}Z", value or ""):
        raise ValueError("bad seendate")
    return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).timestamp()


def normalise_title(title: str) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", title.lower())
    return " ".join(text.split())


def match_coin(title: str) -> str | None:
    """Strict match: coin name present AND at least one crypto context word, in the same headline."""
    low = title.lower()
    for symbol, names in COINS.items():
        if any(re.search(rf"\b{re.escape(n)}\b", low) for n in names):
            if any(re.search(rf"\b{c}\b", low) for c in CONTEXT):
                return symbol
    return None


def parse_artlist(payload: dict[str, Any]) -> list[NewsItem]:
    """Parse a GDELT ArtList JSON response. Bad items are skipped, never trusted partially."""
    items: list[NewsItem] = []
    for raw in payload.get("articles", []) or []:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url", ""))
        scheme = urlsplit(url).scheme
        if scheme not in ("http", "https"):
            continue
        raw_title = re.sub(r"[\x00-\x1f\x7f]", " ", str(raw.get("title", "")))
        title = " ".join(raw_title.split())[:300]
        if not title:
            continue
        domain = registrable_domain(urlsplit(url).hostname or "")
        try:
            seen = parse_seendate(str(raw.get("seendate", "")))
        except ValueError:
            continue
        items.append(
            NewsItem(
                url=url[:2000],
                title=title,
                domain=domain,
                language=str(raw.get("language", ""))[:32],
                seen_utc=seen,
                coin=match_coin(title),
            )
        )
    return items


def deduplicate(items: list[NewsItem]) -> list[NewsItem]:
    """Drop syndicated copies: same normalised title (within the same coin) keeps the earliest item."""
    seen: dict[tuple[str, str | None], NewsItem] = {}
    for it in sorted(items, key=lambda i: i.seen_utc):
        key = (normalise_title(it.title), it.coin)
        if key not in seen:
            seen[key] = it
    return list(seen.values())


def evidence_level(items: list[NewsItem], coin: str, now: float, official_domains: frozenset[str] = frozenset()) -> str:
    """'confirmed' (2+ independent outlets, or one verified official source), 'reported' (1 outlet), or 'none'.
    Stale items (older than 6 h) do not count."""
    fresh = [i for i in deduplicate(items) if i.coin == coin and now - i.seen_utc <= STALE_AFTER_S]
    outlets = {i.domain for i in fresh}
    if any(i.domain in official_domains for i in fresh) or len(outlets) >= 2:
        return CONFIRMED
    if outlets:
        return REPORTED
    return "none"



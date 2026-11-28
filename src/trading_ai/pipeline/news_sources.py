"""Alternative news sources: Alpha Vantage NEWS_SENTIMENT and NewsData.io crypto news.

Rules:
  * these sources never gate a decision alone. A failed or empty request is recorded as UNAVAILABLE, never as evidence
    against a setup;
  * a headline counts for a coin only when the source's own coin tag AND a strict title match agree;
  * NewsData.io's free plan is delayed (12 hours): its items are stored with delayed=1 and never count as a fresh
    catalyst;
  * API keys travel in request URLs, so every error is sanitized: the message contains only the source name and the
    exception type, never the URL, the query string or the key. Tests prove the key cannot leak.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from trading_ai.pipeline.news import match_coin, registrable_domain

ALPHA_URL = "https://www.alphavantage.co/query"
NEWSDATA_URL = "https://newsdata.io/api/1/crypto"
ALPHA_TICKERS = {"CRYPTO:BTC": "BTC/USD", "CRYPTO:ETH": "ETH/USD", "CRYPTO:SOL": "SOL/USD", "CRYPTO:XRP": "XRP/USD"}
NEWSDATA_COINS = {"bitcoin": "BTC/USD", "ethereum": "ETH/USD", "solana": "SOL/USD", "xrp": "XRP/USD", "ripple": "XRP/USD"}
ALPHA_DAILY_CAP = 25  # free tier, per the Alpha Vantage support page (2026-11-09)
NEWSDATA_DAILY_CREDITS = 200  # NewsData.io free plan, 1 credit per /crypto call (2026-11-09)
NEWSDATA_DELAY_S = 12 * 3600
FUTURE_TOLERANCE_S = 300  # a timestamp more than 5 minutes ahead is bad data, never a fresh catalyst
MAX_BODY_BYTES = 1_000_000
TIMEOUT_S = 15.0


class NewsSourceError(Exception):
    """Sanitized: carries the source name and a fixed reason, never the URL, query string or key."""


@dataclass(frozen=True)
class Article:
    source: str
    url: str
    title: str
    domain: str
    seen_utc: float
    coin: str | None  # strict: source tag AND title agree, else None
    delayed: bool


def redact(text: str, secrets: Iterable[str]) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out


def _quota_take(conn: sqlite3.Connection, source: str, cap: int, now: float) -> bool:
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT used FROM news_quota WHERE day = ? AND source = ?", (day, source)).fetchone()
        used = int(row[0]) if row else 0
        if used >= cap:
            conn.execute("COMMIT")
            return False
        conn.execute("INSERT INTO news_quota (day, source, used) VALUES (?, ?, 1) "
                     "ON CONFLICT(day, source) DO UPDATE SET used = used + 1", (day, source))
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise


def quota_used(conn: sqlite3.Connection, source: str, now: float) -> int:
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    row = conn.execute("SELECT used FROM news_quota WHERE day = ? AND source = ?", (day, source)).fetchone()
    return int(row[0]) if row else 0


def _refuse_constant(token: str) -> Any:
    raise ValueError(f"non-finite token {token}")


def _body(resp: httpx.Response) -> Any:
    if len(resp.content) > MAX_BODY_BYTES:
        raise NewsSourceError("response too large")
    try:
        return json.loads(resp.content, parse_constant=_refuse_constant)
    except ValueError as exc:
        raise NewsSourceError("invalid JSON") from exc


def _seen_alpha(text: str) -> float:
    if not re.fullmatch(r"\d{8}T\d{6}", text or ""):
        raise ValueError("bad time")
    return datetime.strptime(text, "%Y%m%dT%H%M%S").replace(tzinfo=UTC).timestamp()


def _seen_newsdata(text: str) -> float:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", text or ""):
        raise ValueError("bad time")
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp()


def _clean_title(raw: Any) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(raw or ""))
    return " ".join(text.split())[:300]


def parse_alpha(payload: Any, now: float) -> list[Article]:
    if not isinstance(payload, dict):
        raise NewsSourceError("unexpected JSON shape")
    if "Information" in payload or "Note" in payload or "Error Message" in payload:
        raise NewsSourceError("plan or quota limit reported")  # the source's own message is not copied
    feed = payload.get("feed")
    if not isinstance(feed, list):
        raise NewsSourceError("missing feed")
    out: list[Article] = []
    for item in feed:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url", ""))
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        title = _clean_title(item.get("title"))
        try:
            seen = _seen_alpha(str(item.get("time_published", "")))
        except ValueError:
            continue
        if seen > now + FUTURE_TOLERANCE_S:
            continue
        tags = {str(t.get("ticker", "")) for t in item.get("ticker_sentiment", []) if isinstance(t, dict)}
        tagged = next((ALPHA_TICKERS[t] for t in tags if t in ALPHA_TICKERS), None)
        strict = match_coin(title)
        coin = tagged if (tagged and strict == tagged) else None
        out.append(Article("alphavantage", url[:2000], title, registrable_domain(urlsplit(url).hostname or ""),
                           seen, coin, delayed=False))
    return out


def parse_newsdata(payload: Any, now: float) -> list[Article]:
    if not isinstance(payload, dict):
        raise NewsSourceError("unexpected JSON shape")
    if payload.get("status") != "success":
        raise NewsSourceError("plan or quota limit reported")
    results = payload.get("results")
    if not isinstance(results, list):
        raise NewsSourceError("missing results")
    out: list[Article] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("link", ""))
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        title = _clean_title(item.get("title"))
        try:
            seen = _seen_newsdata(str(item.get("pubDate", "")))
        except ValueError:
            continue
        if seen > now + FUTURE_TOLERANCE_S:
            continue
        coins = {str(c).lower() for c in (item.get("coin") or []) if isinstance(c, str)}
        tagged = next((NEWSDATA_COINS[c] for c in coins if c in NEWSDATA_COINS), None)
        strict = match_coin(title)
        coin = tagged if (tagged and strict == tagged) else None
        out.append(Article("newsdata", url[:2000], title, registrable_domain(urlsplit(url).hostname or ""),
                           seen, coin, delayed=True))  # the free plan is delayed: never a fresh catalyst
    return out


async def fetch_alpha(client: httpx.AsyncClient, conn: sqlite3.Connection, key: str, now: float,
                      tickers: tuple[str, ...], reserve: int = 0) -> list[Article]:
    """One NEWS_SENTIMENT request. `reserve` keeps quota back for candidate-specific queries."""
    if not _quota_take(conn, "alphavantage", ALPHA_DAILY_CAP - reserve, now):
        raise NewsSourceError("daily quota reached")
    params = {"function": "NEWS_SENTIMENT", "tickers": ",".join(tickers), "limit": "50", "apikey": key}
    try:
        resp = await client.get(ALPHA_URL, params=params, timeout=TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise NewsSourceError(f"alphavantage request failed: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise NewsSourceError(f"alphavantage HTTP {resp.status_code}")
    return parse_alpha(_body(resp), now)


async def fetch_newsdata(client: httpx.AsyncClient, conn: sqlite3.Connection, key: str, now: float,
                         coins: tuple[str, ...] = ("btc", "eth", "sol", "xrp")) -> list[Article]:
    if not _quota_take(conn, "newsdata", NEWSDATA_DAILY_CREDITS, now):
        raise NewsSourceError("daily quota reached")
    params = {"apikey": key, "coin": ",".join(coins[:5]), "language": "en"}
    try:
        resp = await client.get(NEWSDATA_URL, params=params, timeout=TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise NewsSourceError(f"newsdata request failed: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise NewsSourceError(f"newsdata HTTP {resp.status_code}")
    return parse_newsdata(_body(resp), now)


def store(conn: sqlite3.Connection, articles: list[Article], now: float) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO articles (source, url, title, domain, seen_utc, coin, delayed, retrieved_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(a.source, a.url, a.title, a.domain, a.seen_utc, a.coin, 1 if a.delayed else 0, now) for a in articles],
        )
        conn.execute("COMMIT")
        return conn.total_changes - before
    except Exception:
        conn.execute("ROLLBACK")
        raise


def fresh_catalyst_items(conn: sqlite3.Connection, coin: str, now: float, max_age_s: float = 6 * 3600) -> list[Article]:
    """Items that may count as a fresh catalyst: not delayed, coin-matched, within six hours."""
    rows = conn.execute(
        "SELECT source, url, title, domain, seen_utc, coin, delayed FROM articles "
        "WHERE coin = ? AND delayed = 0 AND seen_utc >= ? AND seen_utc <= ?",
        (coin, now - max_age_s, now + FUTURE_TOLERANCE_S)).fetchall()
    return [Article(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6])) for r in rows]


def fresh_items_any_coin(conn: sqlite3.Connection, now: float, max_age_s: float = 6 * 3600) -> list[Article]:
    """All fresh, non-delayed, coin-matched articles: the set the NEWS triage may label."""
    rows = conn.execute(
        "SELECT source, url, title, domain, seen_utc, coin, delayed FROM articles "
        "WHERE coin IS NOT NULL AND delayed = 0 AND seen_utc >= ? AND seen_utc <= ?",
        (now - max_age_s, now + FUTURE_TOLERANCE_S)).fetchall()
    return [Article(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6])) for r in rows]


def is_fresh(article: Article, now: float) -> bool:
    return not article.delayed and now - article.seen_utc <= 6 * 3600


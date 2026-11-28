"""One live request to each free news source, through the PRODUCTION clients. Reports metrics, never keys.

Keys: read from ALPHA_VANTAGE_TEST_KEY / NEWSDATA_TEST_KEY if set in this terminal, otherwise typed at a HIDDEN prompt
(getpass: nothing is echoed). A key is never printed, logged, or written. One request per source; quotas are counted in
a temporary database, so this does not touch data/pipeline.db.

Usage (one source at a time):
  python scripts/news_live_test.py --source alpha --out data/news_alpha_report.json
  python scripts/news_live_test.py --source newsdata --out data/news_newsdata_report.json
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.pipeline import news_sources  # noqa: E402
from trading_ai.pipeline.news import normalise_title  # noqa: E402
from trading_ai.store.guard import open_pipeline_connection  # noqa: E402
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up  # noqa: E402

ENV = {"alpha": "ALPHA_VANTAGE_TEST_KEY", "newsdata": "NEWSDATA_TEST_KEY"}


def get_key(source: str) -> str:
    key = os.environ.get(ENV[source], "")
    if key:
        return key
    if not sys.stdin.isatty():
        raise SystemExit(f"no key: set {ENV[source]} in this terminal or run interactively")
    return getpass.getpass(f"{source} key (hidden, not stored): ").strip()


def _metrics(items: list[news_sources.Article], now: float) -> dict[str, Any]:
    ages = [round((now - a.seen_utc) / 60, 1) for a in items]
    titles = [normalise_title(a.title) for a in items]
    return {
        "articles": len(items),
        "coin_matched": sum(1 for a in items if a.coin),
        "coins": sorted({a.coin for a in items if a.coin}),
        "fresh_catalyst_eligible": sum(1 for a in items if news_sources.is_fresh(a, now) and a.coin),
        "delayed_items": sum(1 for a in items if a.delayed),
        "newest_age_min": min(ages) if ages else None,
        "median_age_min": statistics.median(ages) if ages else None,
        "duplicate_titles": len(titles) - len(set(titles)),
        "sample_for_manual_coin_check": [[a.coin, a.title[:90]] for a in items if a.coin][:8],
    }


async def run(source: str, key: str, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp())
    plain = sqlite3.connect(tmp / "p.db")
    migrate_up(plain, PIPELINE_MIGRATIONS)
    plain.close()
    conn = open_pipeline_connection(tmp / "p.db")
    now = time.time()
    report: dict[str, Any] = {"source": source, "measured_at_unix": int(now), "ok": False}
    t0 = time.time()
    try:
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            if source == "alpha":
                items = await news_sources.fetch_alpha(
                    client, conn, key, now, ("CRYPTO:BTC", "CRYPTO:ETH", "CRYPTO:SOL", "CRYPTO:XRP"))
            else:
                items = await news_sources.fetch_newsdata(client, conn, key, now)
        report.update(ok=True, **_metrics(items, now))
    except news_sources.NewsSourceError as exc:
        report["error"] = news_sources.redact(str(exc), [key])
    except Exception as exc:  # report the type only; the message could carry a URL with the key
        report["error"] = f"unexpected {type(exc).__name__}"
    finally:
        report["seconds"] = round(time.time() - t0, 2)
        report["quota_used_in_this_test"] = news_sources.quota_used(
            conn, "alphavantage" if source == "alpha" else "newsdata", now)
        conn.close()
    if source == "alpha":
        report["news_sentiment_on_free_key"] = (
            "works" if report["ok"] else
            "plan or quota limit (likely premium-only)" if "plan or quota" in str(report.get("error")) else
            "unknown: request failed")
    return report


def main(argv: list[str] | None = None, transport: httpx.AsyncBaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live news source test (one request, no key output).")
    parser.add_argument("--source", choices=("alpha", "newsdata"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    key = get_key(args.source)
    report = asyncio.run(run(args.source, key, transport))
    text = json.dumps(report, indent=2, sort_keys=True)
    if key and key in text:
        print("internal error: refusing to write a report that contains the key", file=sys.stderr)
        return 3
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    summary = {k: report.get(k) for k in ("source", "ok", "error", "articles", "fresh_catalyst_eligible",
                                          "newest_age_min", "news_sentiment_on_free_key")}
    print(json.dumps(summary))
    print(f"report written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

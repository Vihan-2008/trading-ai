"""Build REAL evidence for the representative Groq and Gemini measurements. Writes data/groq_evidence.json (gitignored).

Headlines (default --news newsdata): one NewsData.io request through the production client. NewsData.io's free plan is
about 12 hours delayed, so every measurement built from this file is labeled a DELAYED-NEWS measurement. The key is
read from NEWSDATA_TEST_KEY if set in this terminal, otherwise typed at a hidden prompt. It is never printed or saved.
Quota is counted in a temporary database, not data/pipeline.db. No headline is invented.
--news gdelt uses one GDELT request through the shared limiter instead; --news none builds setups only.
Setups and SKEPTIC cases: the production chart on the latest real candles (data/backtest_candles.json, public Kraken).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.pipeline import gdelt_client, news_sources  # noqa: E402
from trading_ai.pipeline.scout_chart import chart  # noqa: E402
from trading_ai.store.guard import open_pipeline_connection  # noqa: E402
from trading_ai.store.migrations import PIPELINE_MIGRATIONS, migrate_up  # noqa: E402
from trading_ai.strategies.base import Candles  # noqa: E402
from trading_ai.strategies.indicators import rsi  # noqa: E402

DB = ROOT / "data" / "pipeline.db"
CANDLES = ROOT / "data" / "backtest_candles.json"
OUT = ROOT / "data" / "groq_evidence.json"
DELAYED_LABEL = "DELAYED-NEWS MEASUREMENT: NewsData.io free plan, about 12 hours old; never a fresh catalyst"


def _migrated(path: Path) -> sqlite3.Connection:
    plain = sqlite3.connect(path)
    migrate_up(plain, PIPELINE_MIGRATIONS)
    plain.close()
    return open_pipeline_connection(path)


async def newsdata_headlines() -> tuple[list[news_sources.Article], str]:
    key = os.environ.get("NEWSDATA_TEST_KEY", "")
    if not key:
        if not sys.stdin.isatty():
            raise SystemExit("no key: set NEWSDATA_TEST_KEY in this terminal or run interactively")
        key = getpass.getpass("NewsData.io key (hidden, not stored): ").strip()
    conn = _migrated(Path(tempfile.mkdtemp()) / "p.db")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            items = await news_sources.fetch_newsdata(client, conn, key, time.time())
        return items[:20], "ok (delayed)"
    except news_sources.NewsSourceError as exc:
        return [], "NewsData unavailable: " + news_sources.redact(str(exc), [key])
    finally:
        conn.close()


async def gdelt_headlines() -> tuple[list[list[str]], str]:
    DB.parent.mkdir(exist_ok=True)
    conn = _migrated(DB)
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            res = await gdelt_client.fetch_headlines(conn, client)
        if not res.ok:
            return [], f"GDELT unavailable: {res.reason}"
        return [[i.url, i.title] for i in res.items][:20], "ok"
    finally:
        conn.close()


def _latest(rows: list[list[float]]) -> Candles:
    arr = np.array(rows[-80:], dtype=float)
    return Candles(arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 5])


def setups() -> list[list[object]]:
    if not CANDLES.exists():
        return []
    out = []
    for symbol, tfs in json.loads(CANDLES.read_text(encoding="utf-8")).items():
        rows = tfs.get("1h") or tfs.get("4h")
        if rows and len(rows) >= 80:
            found = chart(symbol, _latest(rows))
            if not isinstance(found, str):
                out.append([symbol, [found.name]])
    return out


def skeptic_cases(delayed: list[news_sources.Article], news_level: str) -> list[dict[str, object]]:
    """Real SKEPTIC evidence from the latest real candles. Delayed headlines are attached as background only."""
    if not CANDLES.exists():
        return []
    from trading_ai.pipeline import strategist
    from trading_ai.pipeline.scout_chart import atr

    cases = []
    for symbol, tfs in json.loads(CANDLES.read_text(encoding="utf-8")).items():
        rows = tfs.get("4h") or tfs.get("1h")
        if not rows or len(rows) < 80:
            continue
        c = _latest(rows)
        found = chart(symbol, c)
        if isinstance(found, str):
            continue
        last = float(c.close[-1])
        a = atr(c)
        proposal, _why = strategist.propose(last, a, found.name, 2 * 0.008 * last + 0.0005 * last)
        if proposal is None:
            continue  # the cost gate refuses it before SKEPTIC would see it
        heads = [[d.title, d.domain, time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(d.seen_utc))]
                 for d in delayed][:10]
        cases.append({"symbol": symbol, "setup": found.name, "last_close": last, "atr": a,
                      "volume_ratio": float(c.volume[-1] / max(np.mean(c.volume[-21:-1]), 1e-9)),
                      "rsi": float(rsi(c.close, 14)[-1]),
                      "entry": last, "stop": last - proposal.stop_atr_multiple * a,
                      "target": last + proposal.target_r * proposal.stop_atr_multiple * a,
                      "horizon_hours": proposal.horizon_hours, "notional": 1500.0,
                      "headlines": heads, "news_level": news_level})
    return cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build real evidence for the capped AI measurements.")
    parser.add_argument("--news", choices=("newsdata", "gdelt", "none"), default="newsdata")
    args = parser.parse_args(argv)
    delayed: list[news_sources.Article] = []
    if args.news == "newsdata":
        delayed, status = asyncio.run(newsdata_headlines())
        headlines = [[a.url, a.title] for a in delayed]
        label, level = DELAYED_LABEL, "delayed (background only)"
    elif args.news == "gdelt":
        headlines, status = asyncio.run(gdelt_headlines())
        label, level = "GDELT headlines (fresh if returned)", "gdelt"
    else:
        headlines, status, label, level = [], "no headlines requested", "setups only", "none"
    evidence = {"news_label": label, "headline_status": status, "headlines": headlines, "setups": setups(),
                "skeptic_cases": skeptic_cases(delayed, level),
                "note": "real headlines and real Kraken candles; nothing invented"}
    OUT.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(f"{label}\nheadlines={len(headlines)} status={status}; setups={len(evidence['setups'])}; "
          f"skeptic_cases={len(evidence['skeptic_cases'])}; written {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

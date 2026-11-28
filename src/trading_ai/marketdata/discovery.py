"""Read-only scan of Kraken's listed pairs against liquidity and listing-status filters.

The scanner only reports. It never changes `app.yaml` or `risk_limits.yaml`, so what the
system trades stays a human decision. A pair that is delisted or suspended shows up as
"not online" here, which is how a delisting becomes visible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from trading_ai.core.config import DiscoveryConfig
from trading_ai.marketdata.kraken import TickerStats


class PairSource(Protocol):
    async def asset_pairs(self) -> dict[str, dict[str, Any]]: ...

    async def ticker_stats(self, pairs: list[str]) -> dict[str, TickerStats]: ...


@dataclass(frozen=True)
class PairReport:
    pair: str  # Kraken pair name, e.g. XBTUSD
    altname: str
    wsname: str  # e.g. XBT/USD
    status: str
    quote_volume_24h: float | None
    spread_pct: float | None
    eligible: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)


def evaluate_pair(
    pair: str,
    meta: dict[str, Any],
    stats: TickerStats | None,
    cfg: DiscoveryConfig,
) -> PairReport:
    """Apply the filters to one pair. Pure function: no I/O."""
    altname = str(meta.get("altname", pair))
    wsname = str(meta.get("wsname", altname))
    status = str(meta.get("status", "unknown"))
    quote_ok = str(meta.get("quote", "")).endswith(cfg.quote.upper())

    base = wsname.split("/")[0].upper()
    excluded = {b.upper() for b in cfg.exclude_bases}

    reasons: list[str] = []
    if status != "online":
        reasons.append(f"status is {status}")
    if not quote_ok:
        reasons.append(f"quote is not {cfg.quote.upper()}")
    if base in excluded:
        reasons.append(f"{base} is a stablecoin or fiat currency")

    qv: float | None = None
    spread: float | None = None
    if stats is None:
        reasons.append("no ticker data")
    elif stats.bid <= 0 or stats.ask <= 0 or stats.ask < stats.bid:
        reasons.append("invalid quote")
    else:
        mid = (stats.bid + stats.ask) / 2
        spread = (stats.ask - stats.bid) / mid
        qv = stats.quote_volume_24h
        if spread > cfg.max_spread_pct:
            reasons.append(f"spread {spread:.3%} above {cfg.max_spread_pct:.3%}")
        if qv < cfg.min_quote_volume_24h:
            reasons.append(f"24h volume {qv:,.0f} below {cfg.min_quote_volume_24h:,.0f}")

    return PairReport(
        pair=pair,
        altname=altname,
        wsname=wsname,
        status=status,
        quote_volume_24h=qv,
        spread_pct=spread,
        eligible=not reasons,
        reasons=tuple(reasons),
    )


async def scan_all(source: PairSource, cfg: DiscoveryConfig) -> tuple[list[PairReport], int]:
    """Every quote-currency market with ticker data, eligible first, by 24h volume. No truncation.
    Returns (reports, markets_found): markets_found is the count of quote-matching markets before any filter."""
    pairs = await source.asset_pairs()
    wanted = {
        name: meta
        for name, meta in pairs.items()
        if str(meta.get("quote", "")).endswith(cfg.quote.upper())
    }
    stats = await source.ticker_stats([str(m.get("altname", n)) for n, m in wanted.items()])

    reports = []
    for name, meta in wanted.items():
        alt = str(meta.get("altname", name))
        st = stats.get(alt) or stats.get(name)
        reports.append(evaluate_pair(name, meta, st, cfg))

    reports.sort(key=lambda r: (not r.eligible, -(r.quote_volume_24h or 0.0)))
    return reports, len(wanted)


async def scan(source: PairSource, cfg: DiscoveryConfig) -> list[PairReport]:
    """Display helper for `trading-ai markets scan`: the top_n reports only. The pipeline uses scan_all."""
    reports, _ = await scan_all(source, cfg)
    return reports[: cfg.top_n]


def exclusion_counts(reports: list[PairReport]) -> dict[str, int]:
    """Count exclusions by reason category. A market with two reasons is counted under both."""
    counts: dict[str, int] = {}
    for r in reports:
        for reason in r.reasons:
            if reason.startswith("24h"):
                key = "volume below minimum"
            elif reason.startswith("spread"):
                key = "spread above maximum"
            else:
                key = reason
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

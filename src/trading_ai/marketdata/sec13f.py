"""Quarterly stock holdings of big institutions (banks, insurers, investment banks) from SEC Form 13F.

Read-only, public EDGAR data, no key. The SEC asks every automated client to name itself and give a
contact in the User-Agent (its "fair access" policy) and to stay under 10 requests a second, so this
client only runs when SEC_USER_AGENT is set (the owner's own contact, entered with set-secrets.ps1) and
spaces its requests out.

A 13F lists long US equity positions at quarter end and is filed up to 45 days later, so it is old
news: it is keyed on the FILING date. Banks' filings are dominated by client accounts and hedges, so
their changes are weak evidence; conviction holders (Berkshire, Markel, Loews) say more. Only share
counts are compared across quarters (values move with prices); option rows and bond (PRN) rows are
dropped, and rows are summed per CUSIP. Amendments and notice-only filings are skipped.
"""

from __future__ import annotations

import asyncio
import bisect
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

ALLOWED = {
    "data.sec.gov": ("/submissions/",),
    "www.sec.gov": ("/Archives/edgar/data/", "/files/company_tickers.json"),
}
MAX_JSON = 20 * 1024 * 1024
MAX_TABLE = 150 * 1024 * 1024  # the largest bank filings run to tens of MB; streamed, never held whole
TOP_HOLDINGS = 500  # per filing, by value
_UA_RE = re.compile(r"^[\x20-\x7e]{3,150}$")
_SUFFIX = frozenset({
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC", "LLC", "LP",
    "SA", "NV", "AG", "SE", "DEL", "NEW", "THE", "HOLDINGS", "HLDGS", "GROUP", "GRP", "CL", "CLASS", "COM",
    "SHS", "ORD", "COMMON", "STOCK", "STK", "CAP", "ADR", "SPONSORED", "SPON",
})

# 13F issuer names use the SEC's 13(f) list abbreviations ("OCCIDENTAL PETE CORP", "BANK AMER CORP",
# "CAPITAL ONE FINL CORP"); company_tickers.json spells them out. Both sides map to the short form.
_ABBREV = {
    "AMERICA": "AMER", "AMERICAN": "AMER", "PETROLEUM": "PETE", "FINANCIAL": "FINL", "INTERNATIONAL": "INTL",
    "SERVICES": "SVCS", "SYSTEMS": "SYS", "MANAGEMENT": "MGMT", "MOTORS": "MTRS", "ENTERTAINMENT": "ENTMT",
    "NATIONAL": "NATL", "RESOURCES": "RES", "PROPERTIES": "PPTYS", "INDUSTRIES": "INDS", "LABORATORIES": "LABS",
    "TECHNOLOGY": "TECH", "TECHNOLOGIES": "TECH", "ELECTRIC": "ELEC", "MATERIALS": "MATLS",
    "PRODUCTS": "PRODS", "PHARMACEUTICALS": "PHARMACEUTICALS", "COMMUNICATIONS": "COMMUNICATIONS",
    "BANCORPORATION": "BANCORP", "SOLUTIONS": "SOLUTIONS", "INVESTMENT": "INVT", "INVESTMENTS": "INVTS",
    "INSURANCE": "INS", "HEALTHCARE": "HEALTHCARE", "ENTERPRISES": "ENTERPRISES", "CORPORATION": "CORP",
    # seen unmatched in live filings (Markel, Berkshire): TEXAS INSTRS, UNION PAC, LOWES COS, ...
    "INSTRUMENTS": "INSTRS", "PACIFIC": "PAC", "SOUTHERN": "SOUTHN", "WORKS": "WKS", "GENERAL": "GEN",
    "COMPANIES": "COS", "NEVADA": "NEV", "MANAGMT": "MGMT", "MACHINES": "MACHS", "TRUST": "TR",
    "WHOLESALE": "WHSL", "RESEARCH": "RESH", "MARKETS": "MKTS", "RAILWAY": "RY",
}
_STOP = frozenset({"OF", "AND", "THE"})
_CLASS_WORDS = frozenset({"CL", "CLASS", "SER", "SERIES"})
# where a company is incorporated, written after its legal suffix
_PLACES = frozenset({
    "IRELAND", "BERMUDA", "NETHERLANDS", "SWITZERLAND", "JERSEY", "LUXEMBOURG", "CANADA", "UK", "BC",
    "NC", "NY", "NJ", "PA", "MD", "VA", "OH", "TX", "MN", "WI", "MA", "CT", "GA", "FL", "IL", "CA",
})
# 13F issuer names are often cut off at 28 characters ("OLD DOMINION FREIGHT LINE IN"), 27 once a
# trailing space is stripped ("ENTERPRISE PRODS PARTNERS L")
_TRUNCATED_AT = 27


class SecError(RuntimeError):
    pass


def valid_user_agent(ua: str | None) -> bool:
    return bool(ua) and bool(_UA_RE.fullmatch(ua or "")) and "@" in (ua or "")


def _tokens(name: str) -> list[str]:
    up = re.sub(r"\s*/[A-Z]{2,4}/?\s*$", "", name.upper().strip())  # "/DE/" state of incorporation
    up = up.replace("'", "").replace("’", "")  # "MACY'S" = "MACYS"
    up = re.sub(r"\b([A-Z])\.([A-Z])\.?", r"\1\2", up)  # "L.P." = "LP", "N.V." = "NV"
    up = re.sub(r"\bNEW YORK\b", "NY", up)  # "BANK OF NY MELLON"; NEW alone is a suffix
    toks = re.sub(r"[^A-Z0-9 ]", " ", up.replace("&", " AND ").replace(".COM", " COM")).split()
    # share-class letters: "META PLATFORMS CL A ORD", "LIBERTY MEDIA SER C"
    toks = [t for i, t in enumerate(toks) if not (len(t) == 1 and i and toks[i - 1] in _CLASS_WORDS)]
    if len(up) >= _TRUNCATED_AT and toks and toks[-1] not in _SUFFIX \
            and any(s.startswith(toks[-1]) for s in _SUFFIX):
        toks = toks[:-1]  # a suffix cut off mid-word: "... GROUP IN", "... TECH LT", "... CHEMICALS I"
    while len(toks) > 2 and toks[-1] in _PLACES and toks[-2] in _SUFFIX:
        toks = toks[:-1]  # "ACCENTURE PLC IRELAND", "INVESTORS TITLE CO NC"
    # never drop the first word: "NEW YORK TIMES", but "CHEVRON CORP NEW"
    return [_ABBREV.get(t, t) for i, t in enumerate(toks) if t not in _STOP and (i == 0 or t not in _SUFFIX)]


def norm_name(name: str) -> str:
    """Issuer names as filed vs as listed ("AMAZON COM INC" / "Amazon.com, Inc.") -> one key."""
    return " ".join(_tokens(name))


def _fallback_keys(name: str) -> list[str]:
    """Looser keys for names whose words are reordered ("DISNEY WALT" / "Walt Disney") or spaced
    differently ("SIRIUSXM" / "Sirius XM")."""
    toks = _tokens(name)
    return ["~" + " ".join(sorted(toks)), "=" + "".join(toks)] if toks else []


class TickerMap(dict[str, str]):
    """Normalised company name -> ticker, with a prefix search for 13F names cut off mid-word
    ("TAIWAN SEMICONDUCTOR MANUFAC")."""

    _names: list[str] | None = None

    def by_prefix(self, prefix: str) -> str | None:
        """The one ticker whose name starts with `prefix`; None when no company or several match."""
        if self._names is None:
            self._names = sorted(k for k in self if k[:1] not in ("~", "="))
        found: set[str] = set()
        for k in self._names[bisect.bisect_left(self._names, prefix):]:
            if not k.startswith(prefix):
                break
            found.add(self[k])
            if len(found) > 1:
                return None
        return found.pop() if found else None


def ticker_map(company_tickers: Any) -> TickerMap:
    """SEC company_tickers.json -> normalised company name -> ticker (first listed share class wins),
    plus the looser fallback keys when exactly one company has them."""
    out = TickerMap()
    loose: dict[str, str | None] = {}
    rows = company_tickers.values() if isinstance(company_tickers, dict) else []
    for r in rows:
        if not isinstance(r, dict):
            continue
        t, title = r.get("ticker"), r.get("title")
        if isinstance(t, str) and isinstance(title, str) and re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", t):
            sym = t.replace("-", ".")
            key = norm_name(title)
            out.setdefault(key, sym)
            for k in _fallback_keys(title):
                if k not in loose:
                    loose[k] = out[key]
                elif loose[k] != out[key]:
                    loose[k] = None  # two companies share it: ambiguous, never used
    out.update({k: v for k, v in loose.items() if v is not None})
    return out


def lookup_ticker(tickers: dict[str, str], name: str) -> str | None:
    """Ticker for a 13F issuer name: the exact normalised name first, then the looser keys, then (for a
    name long enough to have been cut off) the one listed company whose name starts with it."""
    key = norm_name(name)
    hit = tickers.get(key)
    if hit:
        return hit
    for k in _fallback_keys(name):
        if k in tickers:
            return tickers[k]
    if isinstance(tickers, TickerMap) and len(name.strip()) >= _TRUNCATED_AT and len(key) >= 12:
        return tickers.by_prefix(key)
    return None


@dataclass(frozen=True)
class Filing13F:
    cik: str
    filer: str
    accession: str
    filed_on: str
    period: str  # quarter end the holdings are as of


def parse_submissions(data: Any, cik: str) -> tuple[str, list[Filing13F]]:
    """(filer name, original 13F-HR filings newest first). Amendments / notices are left out."""
    if not isinstance(data, dict):
        raise SecError("submissions: unexpected payload")
    name = str(data.get("name") or f"CIK {cik}")[:80]
    recent = ((data.get("filings") or {}).get("recent") or {})
    cols = [recent.get(k) or [] for k in ("form", "accessionNumber", "filingDate", "reportDate")]
    out = []
    for form, acc, filed, period in zip(*cols, strict=False):
        if form == "13F-HR" and isinstance(acc, str) and re.fullmatch(r"[0-9\-]{10,25}", acc) and filed and period:
            out.append(Filing13F(str(int(cik)), name, acc, str(filed), str(period)))
    out.sort(key=lambda f: (f.filed_on, f.accession), reverse=True)
    return name, out


@dataclass
class Position:
    name: str
    cusip: str
    shares: float = 0.0
    value: float = 0.0
    classes: set[str] = field(default_factory=set)


class _TableParser:
    """Incremental 13F information-table parser (fed raw chunks as they download)."""

    def __init__(self) -> None:
        self._p: ET.XMLPullParser[ET.Element] = ET.XMLPullParser(events=("end",))
        self._started = False
        self.positions: dict[str, Position] = {}
        self.rows = 0

    def feed(self, chunk: bytes) -> None:
        if not self._started:
            self._started = True
            head = chunk[:4096].upper()
            if b"<!DOCTYPE" in head or b"<!ENTITY" in head:  # a DTD can only come before the root
                raise SecError("information table declares a DTD; refused")
        self._p.feed(chunk)
        for event in self._p.read_events():
            el = event[1] if len(event) > 1 else None
            if not isinstance(el, ET.Element) or el.tag.rsplit("}", 1)[-1] != "infoTable":
                continue
            self.rows += 1
            f = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in el.iter()}
            el.clear()
            if f.get("putCall") or (f.get("sshPrnamtType") or "SH").upper() != "SH":
                continue  # options and bond principal amounts are not share holdings
            cusip = (f.get("cusip") or "").upper()
            try:
                shares, value = float(f.get("sshPrnamt") or 0), float(f.get("value") or 0)
            except ValueError:
                continue
            if not re.fullmatch(r"[0-9A-Z]{9}", cusip) or shares <= 0:
                continue
            pos = self.positions.setdefault(cusip, Position(f.get("nameOfIssuer") or "", cusip))
            pos.shares += shares
            pos.value += value
            if f.get("titleOfClass"):
                pos.classes.add(f["titleOfClass"].upper()[:30])

    def close(self) -> None:
        self._p.close()


def parse_info_table(xml_bytes: bytes) -> dict[str, Position]:
    p = _TableParser()
    for i in range(0, len(xml_bytes), 65536):
        p.feed(xml_bytes[i:i + 65536])
    p.close()
    return p.positions


def pick_table(index: Any) -> str | None:
    """The information-table XML among a filing's documents (the largest XML that is not the cover)."""
    items = ((index or {}).get("directory") or {}).get("item") or [] if isinstance(index, dict) else []
    best: tuple[int, str] | None = None
    for it in items:
        name = it.get("name") if isinstance(it, dict) else None
        if not isinstance(name, str) or not name.lower().endswith(".xml") or name.lower() == "primary_doc.xml":
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,80}", name):
            continue
        try:
            size = int(it.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if best is None or size > best[0]:
            best = (size, name)
    return best[1] if best else None


class SecClient:
    def __init__(self, user_agent: str, *, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 60.0, gap_s: float = 0.25,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not valid_user_agent(user_agent):
            raise SecError("SEC_USER_AGENT must be a name and a contact email, e.g. 'Jane Doe jane@example.com'")
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False,
                                         headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"})
        self._gap, self._sleep, self._clock = gap_s, sleep, clock
        self._last = -1e9

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def check_url(url: httpx.URL) -> None:
        prefixes = ALLOWED.get(url.host or "")
        if url.scheme != "https" or prefixes is None:
            raise SecError(f"refusing request to host {url.host!r}")
        if ".." in url.path or not any(url.path.startswith(p) for p in prefixes):
            raise SecError(f"refusing request to path {url.path!r}")

    async def _pace(self) -> None:
        wait = self._gap - (self._clock() - self._last)
        if wait > 0:
            await self._sleep(wait)
        self._last = self._clock()

    async def _json(self, url_s: str) -> Any:
        url = httpx.URL(url_s)
        self.check_url(url)
        await self._pace()
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as e:
            raise SecError(f"sec {url.path}: {type(e).__name__}") from None
        if resp.status_code != 200:
            raise SecError(f"sec {url.path}: HTTP {resp.status_code}")
        if len(resp.content) > MAX_JSON:
            raise SecError(f"sec {url.path}: response too large")
        try:
            return json.loads(resp.content)
        except ValueError:
            raise SecError(f"sec {url.path}: not JSON") from None

    async def submissions(self, cik: str) -> tuple[str, list[Filing13F]]:
        c = int(cik)
        return parse_submissions(await self._json(f"https://data.sec.gov/submissions/CIK{c:010d}.json"), str(c))

    async def company_tickers(self) -> TickerMap:
        return ticker_map(await self._json("https://www.sec.gov/files/company_tickers.json"))

    async def holdings(self, f: Filing13F) -> dict[str, Position]:
        base = f"https://www.sec.gov/Archives/edgar/data/{int(f.cik)}/{f.accession.replace('-', '')}"
        table = pick_table(await self._json(base + "/index.json"))
        if table is None:
            raise SecError(f"{f.accession}: no information table")
        url = httpx.URL(f"{base}/{table}")
        self.check_url(url)
        await self._pace()
        parser = _TableParser()
        size = 0
        try:
            async with self._client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise SecError(f"sec {url.path}: HTTP {resp.status_code}")
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_TABLE:
                        raise SecError(f"sec {url.path}: information table too large")
                    parser.feed(chunk)
            parser.close()
        except httpx.HTTPError as e:
            raise SecError(f"sec {url.path}: {type(e).__name__}") from None
        except ET.ParseError:
            raise SecError(f"sec {url.path}: malformed XML") from None
        return parser.positions

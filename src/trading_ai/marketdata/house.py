"""US House members' stock trades from the Clerk's public STOCK Act reports (read-only).

Source: disclosures-clerk.house.gov, no key. A yearly ZIP holds an XML index of every filing;
periodic transaction reports (FilingType "P") are PDFs. E-filed reports are generated PDFs read
with `pdftext`; scanned paper filings have no text and are recorded as unreadable, never guessed at.

Members have up to 45 days after a trade to report it (and some report late), so a trade is old news
by the time it is public. Everything downstream is keyed on the date the report was FILED, never the
trade date, so nothing here can look ahead.
"""

from __future__ import annotations

import asyncio
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date

import httpx

from trading_ai.marketdata.pdftext import extract_text

ALLOWED_HOST = "disclosures-clerk.house.gov"
ALLOWED_PATH_PREFIXES = ("/public_disc/financial-pdfs/", "/public_disc/ptr-pdfs/")
BASE_URL = "https://" + ALLOWED_HOST
USER_AGENT = "trading-ai/2 (paper-trading research; reads public STOCK Act reports)"
MAX_ZIP = 30 * 1024 * 1024
MAX_PDF = 8 * 1024 * 1024

# "(NVDA) [ST] P 11/05/2026 11/12/2026 $1,001 - $15,000": ticker, asset type, transaction type, trade
# date, notification date, amount range. Text between the asset type and the type (a wrapped asset
# name or a description) is tolerated, but never another "[XX]" (that would be the next row).
TRADE_RE = re.compile(
    r"\(\s*([A-Z][A-Z0-9.\-]{0,9})\s*\)\s*\[\s*([A-Z]{2})\s*\]"
    r"((?:(?!\[[A-Z]{2}\]).){0,300}?)"
    r"(?<![A-Za-z])(P|S\s*\(\s*partial\s*\)|S|E)\s+(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4})\s*"
    r"(\$\s*[\d,]+\s*-\s*\$\s*[\d,]+|Spouse/DC\s+Over\s+\$\s*[\d,]+|Over\s+\$\s*[\d,]+|\$\s*[\d,]+(?:\.\d+)?)",
    re.S,
)
OWNER_RE = re.compile(r"(?:^|\s)(SP|JT|DC)\s+\S")
SIGNAL_ASSET_TYPES = ("ST", "EF", "OP")  # stocks, ETFs, stock options


class HouseError(RuntimeError):
    pass


@dataclass(frozen=True)
class HouseFiling:
    doc_id: str
    member: str
    state_district: str | None
    filed_on: str  # ISO date the report was filed (= when the trades became public)
    year: int


@dataclass(frozen=True)
class HouseTrade:
    row: int
    ticker: str
    asset_type: str
    action: str  # buy | sell | exchange
    partial: bool
    option: str | None  # call | put (asset type OP, from the description)
    owner: str | None  # SP spouse, JT joint, DC dependent child, None = the member
    traded_on: str
    notified_on: str | None
    amount_min: float
    amount_max: float | None


def _iso(mdy: str) -> str | None:
    try:
        m, d, y = (int(x) for x in mdy.strip().split("/"))
        return date(y, m, d).isoformat()
    except (ValueError, TypeError):
        return None


def parse_amount(text: str) -> tuple[float, float | None]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\$\s*([\d,]+(?:\.\d+)?)", text)]
    if "Over" in text:
        return (nums[0] + 1 if nums else 0.0), None
    if len(nums) >= 2:
        return nums[0], nums[1]
    return (nums[0] if nums else 0.0), (nums[0] if nums else None)  # an exact amount


def safe_xml(data: bytes) -> ET.Element:
    """Parse XML from the network. Documents declaring a DTD or entities are refused outright
    (entity expansion is the classic XML attack; these sources never need them)."""
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in data.upper():
        raise ET.ParseError("XML with a DTD or entities is not accepted")
    return ET.fromstring(data)


def parse_index(xml_bytes: bytes, year: int) -> list[HouseFiling]:
    """The yearly index -> periodic transaction reports only (FilingType P)."""
    root = safe_xml(xml_bytes)
    out: list[HouseFiling] = []
    for m in root.iter("Member"):
        if (m.findtext("FilingType") or "").strip() != "P":
            continue
        doc = (m.findtext("DocID") or "").strip()
        filed = _iso(m.findtext("FilingDate") or "")
        if not doc.isdigit() or filed is None:
            continue
        name = " ".join(x for x in ((m.findtext("First") or "").strip(), (m.findtext("Last") or "").strip()) if x)
        suffix = (m.findtext("Suffix") or "").strip()
        out.append(HouseFiling(doc, f"{name} {suffix}".strip()[:80], (m.findtext("StateDst") or "").strip() or None,
                               filed, year))
    return out


def parse_ptr_text(text: str) -> list[HouseTrade]:
    """Rows of one report's text. Rows that do not match the full pattern are skipped, not guessed."""
    flat = re.sub(r"\s+", " ", text)
    matches = list(TRADE_RE.finditer(flat))
    out: list[HouseTrade] = []
    prev_end = 0
    for i, m in enumerate(matches):
        ticker, atype, gap, kind, traded, notified, amount = m.groups()
        traded_on = _iso(traded)
        if traded_on is None:
            continue
        nxt = matches[i + 1].start() if i + 1 < len(matches) else min(len(flat), m.end() + 400)
        lead = flat[prev_end:m.start()]
        around = f"{lead} {gap} {flat[m.end():nxt]}".lower()
        prev_end = m.end()
        option = None
        if atype == "OP":
            option = "call" if re.search(r"\bcalls?\b", around) else "put" if re.search(r"\bputs?\b", around) else None
        owner_m = OWNER_RE.search(lead[-160:])
        kind = re.sub(r"\s+", "", kind)
        lo, hi = parse_amount(amount)
        out.append(HouseTrade(
            row=len(out), ticker=ticker.replace("-", "."), asset_type=atype,
            action={"P": "buy", "E": "exchange"}.get(kind, "sell"), partial="partial" in kind,
            option=option, owner=owner_m.group(1) if owner_m else None, traded_on=traded_on,
            notified_on=_iso(notified), amount_min=lo, amount_max=hi,
        ))
    return out


class HouseClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 30.0,
                 gap_s: float = 1.0, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False,
                                         headers={"User-Agent": USER_AGENT})
        self._gap = gap_s
        self._sleep = sleep
        self._last = 0.0

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def check_url(url: httpx.URL) -> None:
        if url.scheme != "https" or url.host != ALLOWED_HOST:
            raise HouseError(f"refusing request to host {url.host!r}")
        if ".." in url.path or not any(url.path.startswith(p) for p in ALLOWED_PATH_PREFIXES):
            raise HouseError(f"refusing request to path {url.path!r}")

    async def _get(self, path: str, limit: int) -> bytes | None:
        url = httpx.URL(BASE_URL + path)
        self.check_url(url)
        if self._gap:
            await self._sleep(self._gap)  # polite: one request at a time, spaced out
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as e:
            raise HouseError(f"house {url.path}: {type(e).__name__}") from None
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise HouseError(f"house {url.path}: HTTP {resp.status_code}")
        if len(resp.content) > limit:
            raise HouseError(f"house {url.path}: response too large")
        return resp.content

    async def index(self, year: int) -> list[HouseFiling]:
        data = await self._get(f"/public_disc/financial-pdfs/{int(year)}FD.zip", MAX_ZIP)
        if data is None:
            return []
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                name = next((n for n in zf.namelist() if n.lower().endswith(".xml")), None)
                if name is None or zf.getinfo(name).file_size > MAX_ZIP:
                    raise HouseError("house index: no usable XML in the archive")
                xml_bytes = zf.read(name)
        except zipfile.BadZipFile:
            raise HouseError("house index: not a ZIP archive") from None
        try:
            return parse_index(xml_bytes, year)
        except ET.ParseError:
            raise HouseError("house index: malformed XML") from None

    async def report_text(self, filing: HouseFiling) -> str | None:
        """Text of one report ("" for a scanned/unreadable PDF, None when the file is missing)."""
        if not filing.doc_id.isdigit():
            raise HouseError("bad document id")
        data = await self._get(f"/public_disc/ptr-pdfs/{int(filing.year)}/{filing.doc_id}.pdf", MAX_PDF)
        # PDF parsing is CPU-bound; a worker thread keeps the event loop (and the heartbeat) running.
        return None if data is None else await asyncio.to_thread(extract_text, data)

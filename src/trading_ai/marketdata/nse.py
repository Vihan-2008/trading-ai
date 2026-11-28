"""Read-only client and parser for the NSE cash-market bhavcopy (UDiFF format, end of day, no key).

Verified live 2026-11-13: GET
https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip with a
browser-like User-Agent returns 200 with one CSV inside, and 404 on holidays, weekends and before the
file is published. GET only; only `ALLOWED_HOST` and paths under `ALLOWED_PATH_PREFIXES` are allowed;
redirects are never followed. The archive is size-checked before it is decompressed.
"""

from __future__ import annotations

import asyncio
import csv
import io
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import httpx

ALLOWED_HOST = "nsearchives.nseindia.com"
ALLOWED_PATH_PREFIXES = ("/content/cm/BhavCopy_NSE_CM_",)
BASE_URL = f"https://{ALLOWED_HOST}"
IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_CSV_BYTES = 100 * 1024 * 1024
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# NSE rejects obvious non-browser clients; this is a plain desktop browser UA string.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class NseError(RuntimeError):
    pass


@dataclass(frozen=True)
class BhavRow:
    symbol: str  # TckrSymb, e.g. INFY
    isin: str | None
    name: str | None
    trade_date: str  # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    prev_close: float | None
    volume: float
    turnover: float | None  # TtlTrfVal, INR
    lot_size: float


def bhavcopy_path(d: date) -> str:
    return f"/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"


def session_epoch(day: str, t: time) -> float:
    """Epoch seconds of a wall-clock time on an IST date ("2026-11-12", 09:15 -> 03:45 UTC that day)."""
    return datetime.combine(date.fromisoformat(day), t, IST).timestamp()


def _num(v: str | None) -> float | None:
    if v is None:
        return None
    s = v.strip().replace(",", "")
    if not s or s in ("-", "NA"):
        return None
    try:
        out = float(s)
    except ValueError:
        return None
    return out if out == out else None


def _parse_day(v: str | None) -> str | None:
    if not v:
        return None
    s = v.strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_bhavcopy(blob: bytes) -> list[BhavRow]:
    """EQ-series rows from a bhavcopy zip. Malformed rows are skipped, never patched."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as e:
        raise NseError("bhavcopy is not a valid zip") from e
    with zf:
        members = [i for i in zf.infolist() if i.filename.lower().endswith(".csv")]
        if len(members) != 1:
            raise NseError(f"expected one CSV in the bhavcopy, found {len(members)}")
        info = members[0]
        if info.file_size > MAX_CSV_BYTES:
            raise NseError("bhavcopy CSV is larger than expected")
        with zf.open(info) as fh:
            raw = fh.read(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            raise NseError("bhavcopy CSV is larger than expected")
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = {f.strip() for f in (reader.fieldnames or [])}
    needed = {"TradDt", "TckrSymb", "SctySrs", "OpnPric", "HghPric", "LwPric", "ClsPric"}
    if not needed <= fields:
        raise NseError(f"bhavcopy is missing columns: {sorted(needed - fields)}")
    out: list[BhavRow] = []
    for rec in reader:
        r = {(k or "").strip(): (v or "") for k, v in rec.items()}
        if r.get("SctySrs", "").strip() != "EQ":
            continue
        sym = r.get("TckrSymb", "").strip().upper()
        day = _parse_day(r.get("TradDt"))
        o, h, lo, c = (_num(r.get(k)) for k in ("OpnPric", "HghPric", "LwPric", "ClsPric"))
        if not sym or day is None or o is None or h is None or lo is None or c is None:
            continue
        if min(o, h, lo, c) <= 0 or h < max(o, c, lo) or lo > min(o, c):
            continue
        vol = _num(r.get("TtlTradgVol"))
        lot = _num(r.get("NewBrdLotQty"))
        prev = _num(r.get("PrvsClsgPric"))
        turnover = _num(r.get("TtlTrfVal"))
        name = r.get("FinInstrmNm", "").strip()
        isin = r.get("ISIN", "").strip()
        out.append(
            BhavRow(
                symbol=sym,
                isin=isin[:16] or None,
                name=name[:160] or None,
                trade_date=day,
                open=o,
                high=h,
                low=lo,
                close=c,
                prev_close=prev if prev is not None and prev > 0 else None,
                volume=vol if vol is not None and vol >= 0 else 0.0,
                turnover=turnover if turnover is not None and turnover >= 0 else None,
                lot_size=lot if lot is not None and lot >= 1 else 1.0,
            )
        )
    return out


class NseClient:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
        max_attempts: int = 3,
        backoff_s: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._max_attempts = max(1, max_attempts)
        self._backoff_s = backoff_s
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def check_url(url: httpx.URL) -> None:
        if url.scheme != "https" or url.host != ALLOWED_HOST:
            raise NseError(f"refusing request to host {url.host!r}")
        if ".." in url.path or not any(url.path.startswith(p) for p in ALLOWED_PATH_PREFIXES):
            raise NseError(f"refusing request to path {url.path!r}")

    async def _get_bytes(self, url: httpx.URL) -> bytes | None:
        """Body on 200, None on 404. Retries 429/5xx/timeouts with exponential backoff."""
        self.check_url(url)
        last_err = "no attempt made"
        for attempt in range(self._max_attempts):
            try:
                resp = await self._client.get(url)
            except httpx.TimeoutException:
                last_err = "timeout"
            except httpx.HTTPError as e:
                last_err = type(e).__name__
            else:
                if resp.status_code == 200:
                    if len(resp.content) > MAX_ZIP_BYTES:
                        raise NseError("bhavcopy download is larger than expected")
                    return resp.content
                if resp.status_code == 404:
                    return None
                if resp.status_code not in _RETRY_STATUS:
                    raise NseError(f"nse {url.path}: HTTP {resp.status_code}")
                last_err = f"HTTP {resp.status_code}"
            if attempt + 1 < self._max_attempts:
                await self._sleep(self._backoff_s * 2**attempt)
        raise NseError(f"nse {url.path}: failed after {self._max_attempts} attempts ({last_err})")

    async def bhavcopy(self, d: date) -> list[BhavRow] | None:
        """EQ rows for session `d`, or None when NSE has no file for that day (404)."""
        blob = await self._get_bytes(httpx.URL(BASE_URL + bhavcopy_path(d)))
        return None if blob is None else parse_bhavcopy(blob)

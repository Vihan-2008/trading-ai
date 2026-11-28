"""One-time sell codes for the dashboard's real-money Sell all and Remove (docs/LIVE_TRADING_DESIGN.md, section 5.6).

Each live book has its own authenticator secret (RFC 6238: HMAC-SHA1, 6 digits, 30-second steps). The secret is
written by `trading-ai-live set-sell-code` into the executor's private secrets folder and read only by the executor.
The main app, the dashboard and the browser never see it: they pass the plain 6-digit code, and only this module
checks it. Standard library only, no network.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_ai.markets.catalog import CATALOG, next_session_open

STEP_S = 30
DIGITS = 6
ACCEPT_STEPS = range(-2, 2)  # -2..+1 around the executor's clock: typing time, polling and a little clock drift
EXPIRED_STEPS = range(-12, -2)  # a code from the last few minutes: "expired", never counted as a wrong code
CRYPTO_SALE_S = 15 * 60
FILE_PREFIX = "sellcode-"
ISSUER = "JARVIS-Trading"
CODE_RE = re.compile(r"[0-9]{6}")


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    s = secret.strip().upper().replace(" ", "")
    return base64.b32decode(s + "=" * (-len(s) % 8))


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** DIGITS)
    return str(value).zfill(DIGITS)


def step_of(ts: float) -> int:
    return int(ts // STEP_S)


def matching_step(secret: str, code: str, now: float, offsets: range) -> int | None:
    """The time step this code belongs to, among `offsets` around `now`, or None. Every candidate is compared in
    constant time and the loop never stops early."""
    if not CODE_RE.fullmatch(code or ""):
        return None
    base, found = step_of(now), None
    for off in offsets:
        if hmac.compare_digest(code_at(secret, base + off), code) and found is None:
            found = base + off
    return found


def otpauth_uri(secret: str, book: str) -> str:
    """The link an authenticator app reads (as a QR code or pasted). Book ids are [a-z:] only, so the one character
    to escape is the colon (no URL library: this package has no network modules at all)."""
    label = f"{ISSUER}:{book}".replace(":", "%3A")
    return f"otpauth://totp/{label}?secret={secret}&issuer={ISSUER}&digits={DIGITS}&period={STEP_S}"


def sale_deadline(market: str, now: float) -> float:
    """When a sale stops trying: 15 minutes for crypto, the session close for US stocks, the next close (the cut-off
    for official-close orders) for Indian stocks."""
    m = CATALOG[market]
    if m.close_t is None:
        return now + CRYPTO_SALE_S
    tz = ZoneInfo(m.tz)
    day = datetime.fromtimestamp(next_session_open(market, now), tz).date()
    close = datetime.combine(day, m.close_t, tz).timestamp()
    if close <= now:  # opened after today's close (cannot happen with weekday sessions, but never go backwards)
        close = datetime.combine(day + timedelta(days=1), m.close_t, tz).timestamp()
    return close


class SellCodeStore:
    """One secret file per live book, readable only by the executor's user (mode 0600)."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)

    def path(self, book: str) -> Path:
        if not re.fullmatch(r"live:[a-z]+:[a-z]+", book):
            raise ValueError(f"not a live book id: {book!r}")
        return self.dir / f"{FILE_PREFIX}{book.replace(':', '_')}"

    def get(self, book: str) -> str | None:
        try:
            value = self.path(book).read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return None
        try:
            _key(value)
        except (ValueError, TypeError):
            return None
        return value or None

    def has(self, book: str) -> bool:
        return self.get(book) is not None

    def set(self, book: str, secret: str) -> None:
        _key(secret)  # refuse anything that is not base32
        self.dir.mkdir(parents=True, exist_ok=True)
        target = self.path(book)
        tmp = target.with_name(target.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, secret.encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)

    def clear(self, book: str) -> bool:
        try:
            self.path(book).unlink()
            return True
        except FileNotFoundError:
            return False

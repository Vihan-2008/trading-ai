"""Login brute-force protection for the dashboard.

Only attempts that supplied a password and got it wrong are counted. A browser's first visit,
which gets a plain 401 prompt, is not a failure.

Client address: the app sits behind Caddy, which sets X-Real-IP to the real client. That header
is trusted only when the direct peer is a private or loopback address (i.e. our own proxy). The
app's port is bound to localhost on the host, so a public client cannot reach it directly.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from starlette.requests import Request

_HASHER = PasswordHasher()  # Argon2id with the library's defaults
_CACHE_LIMIT = 32


def hash_password(password: str) -> str:
    """Argon2id hash for storing in configuration. The plain password is never stored."""
    return _HASHER.hash(password)


class PasswordChecker:
    """Checks the dashboard password against an Argon2id hash (preferred) or a legacy plain value.

    Argon2 is deliberately slow, and the dashboard makes several requests per page load. A
    successful check is remembered under a keyed HMAC of the credential, which only lives in
    this process's memory, so repeated page loads stay fast. Failures are never remembered, so
    guessing still costs a full Argon2 verification each time.
    """

    def __init__(self, password: str | None = None, password_hash: str | None = None) -> None:
        self._hash = password_hash or None
        self._plain = password.encode() if password and not password_hash else None
        if self._hash is not None:
            try:
                _HASHER.verify(self._hash, "format-check-only")
            except InvalidHashError as e:
                raise ValueError("DASHBOARD_PASSWORD_HASH_B64 does not contain a valid hash") from e
            except VerificationError:
                pass  # well-formed hash; the dummy password is expected to mismatch
        self._key = secrets.token_bytes(32)
        self._ok: set[bytes] = set()

    def check(self, candidate: bytes) -> bool:
        if self._hash is None:
            return self._plain is not None and hmac.compare_digest(candidate, self._plain)
        tag = hmac.new(self._key, candidate, hashlib.sha256).digest()
        if tag in self._ok:
            return True
        try:
            ok = _HASHER.verify(self._hash, candidate.decode("utf-8", "replace"))
        except VerificationError:
            return False
        if ok:
            if len(self._ok) >= _CACHE_LIMIT:
                self._ok.clear()
            self._ok.add(tag)
        return bool(ok)


@dataclass
class FailureResult:
    ip_failures: int
    newly_blocked: bool
    global_failures: int
    global_threshold_crossed: bool


@dataclass
class LoginGuard:
    max_per_ip: int = 5  # wrong passwords from one address before it is blocked
    max_global: int = 20  # wrong passwords from all addresses before a flood alert
    window: float = 900.0  # seconds: failures are counted over this window
    block_for: float = 900.0  # seconds an address stays blocked
    clock: Callable[[], float] = time.monotonic
    _fails: dict[str, deque[float]] = field(default_factory=dict)
    _global: deque[float] = field(default_factory=deque)
    _blocked_until: dict[str, float] = field(default_factory=dict)

    def _prune(self, q: deque[float], now: float) -> None:
        while q and now - q[0] > self.window:
            q.popleft()

    def retry_after(self, ip: str) -> float:
        return max(0.0, self._blocked_until.get(ip, 0.0) - self.clock())

    def record_failure(self, ip: str) -> FailureResult:
        now = self.clock()
        q = self._fails.setdefault(ip, deque())
        self._prune(q, now)
        q.append(now)
        newly_blocked = False
        if len(q) >= self.max_per_ip and self.retry_after(ip) <= 0:
            self._blocked_until[ip] = now + self.block_for
            newly_blocked = True

        self._prune(self._global, now)
        self._global.append(now)
        crossed = len(self._global) == self.max_global  # alert once per flood, not per attempt
        return FailureResult(len(q), newly_blocked, len(self._global), crossed)

    def record_success(self, ip: str) -> None:
        self._fails.pop(ip, None)
        self._blocked_until.pop(ip, None)


# Our own proxy lives on a Docker bridge network (RFC 1918 range) or on loopback.
_TRUSTED_PEERS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def _is_private_peer(peer: str) -> bool:
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in _TRUSTED_PEERS)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    forwarded = request.headers.get("x-real-ip", "").strip()
    if forwarded and _is_private_peer(peer):
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer

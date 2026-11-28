"""The terminal QR code for the sell-code link (live/qr.py) and where `set-sell-code` may draw it."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from trading_ai.live import qr
from trading_ai.live.sellcode import otpauth_uri

TEST_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
# Known vector. This matrix was checked outside the suite with an independent decoder (zxing-cpp 2.3.0 read it back
# as exactly KNOWN_URI), along with 46 other inputs covering versions 1-10. segno 1.6.6 draws a different but equally
# valid matrix for the same text: it adds one extra 0x00 after the terminator, which the standard does not require.
KNOWN_URI = ("otpauth://totp/JARVIS-Trading%3Alive%3Atrading%3Acrypto?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
             "&issuer=JARVIS-Trading&digits=6&period=30")
KNOWN_SHA256 = "ddb13e0595b3756e3193e12fc7dc08249d6b835126b6c83e444f477f8b7940dd"


def _bits(m: list[list[bool]]) -> str:
    return "\n".join("".join("1" if c else "0" for c in row) for row in m)


def test_the_sell_code_link_draws_the_known_vector() -> None:
    uri = otpauth_uri(TEST_SECRET, "live:trading:crypto")
    assert uri == KNOWN_URI
    m = qr.encode(uri.encode())
    assert len(m) == 49 and all(len(r) == 49 for r in m)       # version 8
    assert hashlib.sha256(_bits(m).encode()).hexdigest() == KNOWN_SHA256


def test_reed_solomon_matches_the_standard_example() -> None:
    """ISO/IEC 18004 Annex I: "01234567" as 1-M; its 16 data codewords give these 10 error-correction codewords."""
    data = [0x10, 0x20, 0x0C, 0x56, 0x61, 0x80, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11]
    assert qr._rs_remainder(data, qr._rs_divisor(10)) == [0xA5, 0x24, 0xD4, 0xC1, 0xED, 0x36, 0xC7, 0x87, 0x2C, 0x55]


@pytest.mark.parametrize("text", ["a", "HELLO", "x" * 100, "y" * 213])
def test_structure_finders_timing_and_format(text: str) -> None:
    m = qr.encode(text.encode())
    n = len(m)
    assert (n - 17) % 4 == 0 and 1 <= (n - 17) // 4 <= qr.MAX_VERSION
    finder = [[max(abs(dx), abs(dy)) not in (2, 4) for dx in range(-3, 4)] for dy in range(-3, 4)]
    for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
        assert [row[cx - 3:cx + 4] for row in m[cy - 3:cy + 4]] == finder
    assert [m[6][x] for x in range(8, n - 8)] == [x % 2 == 0 for x in range(8, n - 8)]
    assert m[n - 8][8] is True                                   # the dark module
    # Format bits: both copies agree and decode to error correction M with a valid BCH code.
    first = [m[8][x] for x in (0, 1, 2, 3, 4, 5, 7, 8)] + [m[y][8] for y in (7, 5, 4, 3, 2, 1, 0)]
    bits = sum(int(b) << i for i, b in enumerate(reversed(first))) ^ 0x5412
    assert bits >> 13 == 0b00
    rem = bits >> 10
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    assert (bits >> 10) << 10 | rem == bits


def test_too_long_is_refused() -> None:
    with pytest.raises(qr.QRTooLong):
        qr.encode(b"z" * 214)


def test_terminal_lines_are_black_on_white_with_a_quiet_zone() -> None:
    m = qr.encode(KNOWN_URI.encode())
    lines = qr.terminal_lines(m)
    assert len(lines) == (qr.width(m) + 1) // 2
    for line in lines:
        assert line.startswith("\x1b[30;47m") and line.endswith("\x1b[0m")
        assert len(line) - len("\x1b[30;47m") - len("\x1b[0m") == qr.width(m)
    inner = lines[0][len("\x1b[30;47m"):-len("\x1b[0m")]
    assert inner == " " * qr.width(m)                           # quiet zone on top


def test_set_sell_code_draws_it_only_on_a_wide_interactive_terminal(capsys: Any) -> None:
    from trading_ai.live.cli import show_qr

    assert show_qr(KNOWN_URI, isatty=lambda: False, columns=200) is False
    assert capsys.readouterr().out == "", "nothing is drawn into a pipe or a log"
    assert show_qr(KNOWN_URI, isatty=lambda: True, columns=40) is False
    assert "Widen the terminal to at least 57 columns" in capsys.readouterr().out
    assert show_qr(KNOWN_URI, isatty=lambda: True, columns=80) is True
    assert capsys.readouterr().out.count("\x1b[30;47m") == 29

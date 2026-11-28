"""A small QR code encoder (ISO/IEC 18004, byte mode, error correction M, versions 1-10), standard library only.

Used once: `set-sell-code` draws the sell-code link as a QR code in the owner's own terminal, so the phone can scan
it. The drawing goes to that terminal only (never a log or a file), and the key is always printed as well, so a
terminal too narrow for the code still works. This package has no network modules, so no QR library is pulled in.
"""

from __future__ import annotations

# Error correction M: codewords per block and number of blocks, by version (index 0 unused).
ECC_PER_BLOCK = (0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26)
NUM_BLOCKS = (0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5)
ALIGN = ((), (), (6, 18), (6, 22), (6, 26), (6, 30), (6, 34), (6, 22, 38), (6, 24, 42), (6, 26, 46), (6, 28, 50))
MAX_VERSION = 10
FORMAT_ECC_M = 0b00
QUIET = 4


class QRTooLong(ValueError):
    pass


def _raw_modules(ver: int) -> int:
    n = (16 * ver + 128) * ver + 64
    if ver >= 2:
        align = ver // 7 + 2
        n -= (25 * align - 10) * align - 55
        if ver >= 7:
            n -= 36
    return n


def _data_codewords(ver: int) -> int:
    return _raw_modules(ver) // 8 - ECC_PER_BLOCK[ver] * NUM_BLOCKS[ver]


# ---------------------------------------------------------------- Reed-Solomon over GF(256), polynomial 0x11D
def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


# ---------------------------------------------------------------- codewords
def _codewords(data: bytes, ver: int) -> list[int]:
    capacity = _data_codewords(ver)
    bits: list[int] = []

    def put(value: int, n: int) -> None:
        bits.extend((value >> i) & 1 for i in range(n - 1, -1, -1))

    put(0b0100, 4)                                   # byte mode
    put(len(data), 8 if ver <= 9 else 16)
    for b in data:
        put(b, 8)
    put(0, min(4, capacity * 8 - len(bits)))         # terminator
    put(0, -len(bits) % 8)
    pad = 0xEC
    while len(bits) < capacity * 8:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    blocks_n, ecc_n = NUM_BLOCKS[ver], ECC_PER_BLOCK[ver]
    raw = _raw_modules(ver) // 8
    short_n = blocks_n - raw % blocks_n
    short_len = raw // blocks_n
    divisor = _rs_divisor(ecc_n)
    blocks: list[list[int]] = []
    k = 0
    for i in range(blocks_n):
        size = short_len - ecc_n + (0 if i < short_n else 1)
        dat = words[k:k + size]
        k += size
        blocks.append(dat + ([0] if i < short_n else []) + _rs_remainder(dat, divisor))
    out: list[int] = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != short_len - ecc_n or j >= short_n:   # skip the short blocks' placeholder
                out.append(blk[i])
    return out


# ---------------------------------------------------------------- the matrix
class _Matrix:
    def __init__(self, ver: int) -> None:
        self.ver = ver
        self.size = ver * 4 + 17
        self.m = [[False] * self.size for _ in range(self.size)]
        self.fn = [[False] * self.size for _ in range(self.size)]

    def set_fn(self, x: int, y: int, dark: bool) -> None:
        self.m[y][x] = dark
        self.fn[y][x] = True

    def draw_function_patterns(self) -> None:
        n = self.size
        for i in range(n):
            self.set_fn(6, i, i % 2 == 0)
            self.set_fn(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < n and 0 <= y < n:
                        self.set_fn(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        pos = ALIGN[self.ver]
        last = len(pos) - 1
        for i, ay in enumerate(pos):
            for j, ax in enumerate(pos):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.set_fn(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format(0)
        if self.ver >= 7:
            rem = self.ver
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = self.ver << 12 | rem
            for i in range(18):
                dark = (bits >> i) & 1 == 1
                a, b = n - 11 + i % 3, i // 3
                self.set_fn(a, b, dark)
                self.set_fn(b, a, dark)

    def draw_format(self, mask: int) -> None:
        n = self.size
        data = FORMAT_ECC_M << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412

        def bit(i: int) -> bool:
            return (bits >> i) & 1 == 1

        for i in range(6):
            self.set_fn(8, i, bit(i))
        self.set_fn(8, 7, bit(6))
        self.set_fn(8, 8, bit(7))
        self.set_fn(7, 8, bit(8))
        for i in range(9, 15):
            self.set_fn(14 - i, 8, bit(i))
        for i in range(8):
            self.set_fn(n - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self.set_fn(8, n - 15 + i, bit(i))
        self.set_fn(8, n - 8, True)

    def draw_codewords(self, words: list[int]) -> None:
        n = self.size
        i, total = 0, len(words) * 8
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(n):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = n - 1 - vert if upward else vert
                    if not self.fn[y][x] and i < total:
                        self.m[y][x] = (words[i >> 3] >> (7 - (i & 7))) & 1 == 1
                        i += 1
            right -= 2

    def apply_mask(self, mask: int) -> None:
        for y in range(self.size):
            for x in range(self.size):
                if not self.fn[y][x] and _MASKS[mask](x, y):
                    self.m[y][x] = not self.m[y][x]

    def penalty(self) -> int:
        n, m = self.size, self.m
        score = 0
        for line in (*m, *([m[y][x] for y in range(n)] for x in range(n))):
            score += _line_penalty(list(line), n)
        for y in range(n - 1):
            for x in range(n - 1):
                c = m[y][x]
                if c == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    score += 3
        dark = sum(row.count(True) for row in m)
        total = n * n
        k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
        return score + k * 10


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _line_penalty(line: list[bool], n: int) -> int:
    """Runs of five or more (N1) and finder-like 1:1:3:1:1 patterns with light space (N3), the border counted light."""
    score = 0
    color, run = False, 0
    history = [0] * 7

    def add(length: int) -> None:
        if history[0] == 0:
            length += n
        history.insert(0, length)
        history.pop()

    def finders() -> int:
        k = history[1]
        core = k > 0 and history[2] == history[4] == history[5] == k and history[3] == k * 3
        return int(core and history[0] >= k * 4 and history[6] >= k) + int(core and history[6] >= k * 4 and history[0] >= k)

    for c in line:
        if c == color:
            run += 1
            if run == 5:
                score += 3
            elif run > 5:
                score += 1
        else:
            add(run)
            if not color:
                score += finders() * 40
            color, run = c, 1
    if color:
        add(run)
        run = 0
    add(run + n)
    return score + finders() * 40


def encode(data: bytes) -> list[list[bool]]:
    """The QR matrix (True = dark) for `data`, at the smallest version that holds it, without the quiet zone."""
    for ver in range(1, MAX_VERSION + 1):
        head = 4 + (8 if ver <= 9 else 16)
        if head + 8 * len(data) <= _data_codewords(ver) * 8:
            break
    else:
        raise QRTooLong(f"{len(data)} bytes do not fit a version-{MAX_VERSION} QR code")
    words = _codewords(data, ver)
    best: tuple[int, list[list[bool]]] | None = None
    for mask in range(8):
        q = _Matrix(ver)
        q.draw_function_patterns()
        q.draw_codewords(words)
        q.apply_mask(mask)
        q.draw_format(mask)
        p = q.penalty()
        if best is None or p < best[0]:
            best = (p, q.m)
    assert best is not None
    return best[1]


def terminal_lines(matrix: list[list[bool]]) -> list[str]:
    """Two rows per text line, black on white whatever the terminal's colours, with the four-module quiet zone."""
    n = len(matrix)
    w = n + 2 * QUIET

    def dark(x: int, y: int) -> bool:
        return QUIET <= x < n + QUIET and QUIET <= y < n + QUIET and matrix[y - QUIET][x - QUIET]

    glyph = {(False, False): " ", (True, False): "▀", (False, True): "▄", (True, True): "█"}
    lines = []
    for y in range(0, w, 2):
        row = "".join(glyph[(dark(x, y), dark(x, y + 1))] for x in range(w))
        lines.append(f"\x1b[30;47m{row}\x1b[0m")
    return lines


def width(matrix: list[list[bool]]) -> int:
    return len(matrix) + 2 * QUIET

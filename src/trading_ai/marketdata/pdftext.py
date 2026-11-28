"""Text from simple generated PDFs, standard library only (no PDF dependency).

Built for the House Clerk's electronically filed reports: PDF 1.4, plain (non-stream) objects,
FlateDecode content, the standard security handler with an empty user password (RC4, revisions 2
and 3), and Type0 fonts whose ToUnicode CMaps map 2-byte codes to text. Anything else (scanned paper
filings, AES encryption, object streams) yields "" rather than an error, and callers record that.

Untrusted input: every decompressed stream is capped at MAX_STREAM bytes and the whole document at
MAX_DOC bytes, so a hostile file cannot exhaust memory. Text order follows the content streams; a
space separates text-showing operations and a newline ends each text object, which suits pattern
matching on the result (not layout).
"""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field

MAX_DOC = 8 * 1024 * 1024
MAX_STREAM = 4 * 1024 * 1024
_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")
_OBJ_RE = re.compile(rb"(\d+)\s+(\d+)\s+obj\b")
_REF_RE = rb"(\d+)\s+(\d+)\s+R"


class PdfError(ValueError):
    pass


def rc4(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for n, b in enumerate(data):
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out[n] = b ^ s[(s[i] + s[j]) % 256]
    return bytes(out)


def _inflate(raw: bytes) -> bytes:
    d = zlib.decompressobj()
    out = d.decompress(raw, MAX_STREAM)
    if d.unconsumed_tail:
        raise PdfError("stream too large")
    return out


def _pdf_string(tok: bytes) -> bytes:
    """A dictionary value written as <hex> or (literal) -> raw bytes."""
    tok = tok.strip()
    if tok.startswith(b"<"):
        return bytes.fromhex(re.sub(rb"\s", b"", tok[1:-1]).decode("ascii"))
    return _unescape(tok[1:-1])


def _unescape(body: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(body):
        c = body[i]
        if c != 0x5C:  # backslash
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= len(body):
            break
        e = body[i]
        simple = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
        if e in simple:
            out.append(simple[e])
            i += 1
        elif e in b"01234567":
            m = re.match(rb"[0-7]{1,3}", body[i:])
            assert m is not None
            out.append(int(m.group(0), 8) & 0xFF)
            i += len(m.group(0))
        elif e in b"\r\n":  # line continuation
            i += 2 if body[i:i + 2] == b"\r\n" else 1
        else:
            out.append(e)
            i += 1
    return bytes(out)


@dataclass
class _Obj:
    num: int
    gen: int
    head: bytes  # the object's text up to "stream" (or all of it)
    raw: bytes | None = None  # stream bytes as stored


@dataclass
class _Doc:
    objs: dict[int, _Obj] = field(default_factory=dict)
    key: bytes | None = None
    key_len: int = 0

    def stream(self, num: int) -> bytes:
        o = self.objs.get(num)
        if o is None or o.raw is None:
            return b""
        data = o.raw
        if self.key is not None:
            k = hashlib.md5(self.key + struct.pack("<I", o.num)[:3] + struct.pack("<H", o.gen)).digest()
            data = rc4(k[: min(self.key_len + 5, 16)], data)
        if re.search(rb"/Filter\s*\[?\s*/FlateDecode", o.head):
            data = _inflate(data)
        elif b"/Filter" in o.head:
            return b""  # images and other filters carry no text
        return data

    def ref(self, head: bytes, key: bytes) -> int | None:
        m = re.search(rb"/" + key + rb"\s+" + _REF_RE, head)
        return int(m.group(1)) if m else None


def _parse(data: bytes) -> _Doc:
    doc = _Doc()
    starts = list(_OBJ_RE.finditer(data))
    for n, m in enumerate(starts):
        end = data.find(b"endobj", m.end())
        if end < 0:
            end = starts[n + 1].start() if n + 1 < len(starts) else len(data)
        body = data[m.end():end]
        obj = _Obj(int(m.group(1)), int(m.group(2)), body)
        s = re.search(rb">>\s*stream(\r\n|\n|\r)", body)
        if s:
            obj.head = body[: s.start() + 2]
            start = s.end()
            ln = re.search(rb"/Length\s+(\d+)(\s+\d+\s+R)?", obj.head)
            raw: bytes | None = None
            if ln and not ln.group(2):
                raw = body[start:start + int(ln.group(1))]
            if raw is None or not body[start + len(raw):].lstrip().startswith(b"endstream"):
                stop = body.rfind(b"endstream")
                raw = body[start:stop].rstrip(b"\r\n") if stop > start else body[start:]
            obj.raw = raw
        doc.objs[obj.num] = obj
    _decryptor(data, doc)
    return doc


def _decryptor(data: bytes, doc: _Doc) -> None:
    m = re.search(rb"/Encrypt\s+" + _REF_RE, data)
    if not m:
        return
    enc = doc.objs.get(int(m.group(1)))
    ident = re.search(rb"/ID\s*\[\s*(<[0-9A-Fa-f\s]*>|\((?:\\.|[^\\)])*\))", data)
    if enc is None or ident is None:
        raise PdfError("encrypted PDF without its key material")
    head = enc.head

    def num(k: bytes, default: int) -> int:
        v = re.search(rb"/" + k + rb"\s+(-?\d+)", head)
        return int(v.group(1)) if v else default

    def string(k: bytes) -> bytes:
        v = re.search(rb"/" + k + rb"\s*(<[0-9A-Fa-f\s]*>|\((?:\\.|[^\\)])*\))", head, re.S)
        if not v:
            raise PdfError(f"encryption dictionary lacks /{k.decode()}")
        return _pdf_string(v.group(1))

    if not re.search(rb"/Filter\s*/Standard", head):
        raise PdfError("unsupported security handler")
    v, r = num(b"V", 0), num(b"R", 0)
    if v not in (1, 2) or r not in (2, 3):
        raise PdfError(f"unsupported encryption V{v} R{r} (AES needs a PDF library)")
    n = 5 if r == 2 else num(b"Length", 40) // 8
    h = hashlib.md5(_PAD + string(b"O") + struct.pack("<i", num(b"P", 0)) + _pdf_string(ident.group(1)))
    key = h.digest()
    if r >= 3:
        for _ in range(50):
            key = hashlib.md5(key[:n]).digest()
    doc.key, doc.key_len = key[:n], n
    doc.objs.pop(enc.num, None)  # never decrypt the encryption dictionary itself


def _cmap(text: bytes) -> tuple[dict[int, str], int]:
    """ToUnicode CMap -> (code -> text, code width in bytes)."""
    out: dict[int, str] = {}
    width = 1
    cs = re.search(rb"begincodespacerange\s*<([0-9A-Fa-f]+)>", text)
    if cs:
        width = max(1, len(cs.group(1)) // 2)

    def u(hexs: bytes) -> str:
        b = bytes.fromhex(hexs.decode("ascii"))
        return b.decode("utf-16-be", errors="replace")

    for block in re.findall(rb"beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            out[int(src, 16)] = u(dst)
    for block in re.findall(rb"beginbfrange(.*?)endbfrange", text, re.S):
        for lo, hi, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])", block):
            a, b = int(lo, 16), int(hi, 16)
            if b - a > 65535:
                continue
            if dst.startswith(b"<"):
                base = bytes.fromhex(dst[1:-1].decode("ascii"))
                head, last = base[:-2], int.from_bytes(base[-2:], "big") if len(base) >= 2 else 0
                for i, code in enumerate(range(a, b + 1)):
                    out[code] = (head + (last + i).to_bytes(2, "big")).decode("utf-16-be", errors="replace")
            else:
                for i, h in enumerate(re.findall(rb"<([0-9A-Fa-f]*)>", dst)):
                    out[a + i] = u(h)
    return out, width


_TOKEN = re.compile(rb"\s*(?:(%[^\r\n]*)|(\()|(<<|>>)|<([0-9A-Fa-f\s]*)>|(\[|\])|(/[^\s/\[\]()<>{}%]*)"
                    rb"|([+-]?(?:\d+\.?\d*|\.\d+))|([A-Za-z'\"*]+))")


def _literal(data: bytes, i: int) -> tuple[bytes, int]:
    """Body of a (...) string starting after its "(" -> (bytes, index after the closing ")")."""
    depth, j = 1, i
    while j < len(data):
        c = data[j]
        if c == 0x5C:
            j += 2
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return _unescape(data[i:j]), j + 1
        j += 1
    return _unescape(data[i:]), len(data)


class _Name(bytes):
    """A /Name operand (kept apart from string operands, which are plain bytes)."""


def _decode(raw: bytes, font: tuple[dict[int, str], int] | None) -> str:
    if font is None or not font[0]:
        return raw.decode("latin-1")
    cmap, w = font
    return "".join(cmap.get(int.from_bytes(raw[k:k + w], "big"), "") for k in range(0, len(raw) - w + 1, w))


def _show(content: bytes, fonts: dict[bytes, tuple[dict[int, str], int]],
          do: Callable[[bytes], str] = lambda _n: "") -> str:
    out: list[str] = []
    stack: list[object] = []
    array: list[object] | None = None
    font: tuple[dict[int, str], int] | None = None
    i = 0
    while i < len(content):
        m = _TOKEN.match(content, i)
        if not m or m.end() == i:
            i += 1
            continue
        i = m.end()
        comment, lpar, dict_d, hexs, brk, name, number, op = m.groups()
        if comment is not None or dict_d is not None:
            continue
        if lpar is not None:
            s, i = _literal(content, i)
            (array if array is not None else stack).append(s)
        elif hexs is not None:
            h = re.sub(rb"\s", b"", hexs)
            val = bytes.fromhex((h + b"0" if len(h) % 2 else h).decode("ascii"))
            (array if array is not None else stack).append(val)
        elif brk == b"[":
            array = []
        elif brk == b"]":
            stack.append(array or [])
            array = None
        elif name is not None:
            stack.append(_Name(name[1:]))
        elif number is not None:
            (array if array is not None else stack).append(float(number))
        elif op is not None:
            if op == b"Tf" and len(stack) >= 2 and isinstance(stack[-2], _Name):
                font = fonts.get(bytes(stack[-2]))
            elif op == b"Do" and stack and isinstance(stack[-1], _Name):
                out.append(do(bytes(stack[-1])))
            elif op in (b"Tj", b"'", b'"') and stack and isinstance(stack[-1], bytes) \
                    and not isinstance(stack[-1], _Name):
                out.append(" " + _decode(stack[-1], font))
            elif op == b"TJ" and stack and isinstance(stack[-1], list):
                parts = []
                for el in stack[-1]:
                    if isinstance(el, bytes) and not isinstance(el, _Name):
                        parts.append(_decode(el, font))
                    elif isinstance(el, float) and el < -200:
                        parts.append(" ")
                out.append(" " + "".join(parts))
            elif op == b"ET":
                out.append("\n")
            stack.clear()
    return "".join(out)


def extract_text(data: bytes, max_pages: int = 30) -> str:
    """All text of the document's pages, in content-stream order ("" for scans / unsupported files)."""
    if len(data) > MAX_DOC or not data.startswith(b"%PDF"):
        return ""
    try:
        doc = _parse(data)
    except PdfError:
        return ""
    font_cache: dict[int, tuple[dict[int, str], int]] = {}

    def font_of(num: int) -> tuple[dict[int, str], int]:
        if num not in font_cache:
            o = doc.objs.get(num)
            tu = doc.ref(o.head, b"ToUnicode") if o else None
            font_cache[num] = _cmap(doc.stream(tu)) if tu else ({}, 1)
        return font_cache[num]

    def resources(head: bytes) -> bytes:
        res = doc.ref(head, b"Resources")
        return doc.objs[res].head if res and res in doc.objs else head

    def named(res_head: bytes, kind: bytes) -> dict[bytes, int]:
        """/Font << /F1 7 0 R ... >> (inline or by reference) -> {b"F1": 7}."""
        d = re.search(rb"/" + kind + rb"\s*<<(.*?)>>", res_head, re.S)
        if not d:
            ref = doc.ref(res_head, kind)
            d = re.search(rb"<<(.*?)>>", doc.objs[ref].head, re.S) if ref and ref in doc.objs else None
        if not d:
            return {}
        return {k: int(v) for k, v, _ in re.findall(rb"/([^\s/<>\[\]]+)\s+(\d+)\s+(\d+)\s+R", d.group(1))}

    def render(content: bytes, res_head: bytes, depth: int) -> str:
        fonts = {k: font_of(v) for k, v in named(res_head, b"Font").items()}
        xobjects = named(res_head, b"XObject")

        def do(name: bytes) -> str:  # a form XObject is a sub-page with its own resources
            num = xobjects.get(name)
            o = doc.objs.get(num) if num is not None else None
            if o is None or depth >= 3 or not re.search(rb"/Subtype\s*/Form", o.head):
                return ""
            return render(doc.stream(o.num), resources(o.head), depth + 1)

        return _show(content, fonts, do)

    texts: list[str] = []
    try:
        for page in _pages(doc)[:max_pages]:
            cm = re.search(rb"/Contents\s*(\[[^\]]*\]|\d+\s+\d+\s+R)", page.head)
            refs = [int(x) for x, _ in re.findall(_REF_RE, cm.group(1))] if cm else []
            texts.append(render(b"\n".join(doc.stream(r) for r in refs), resources(page.head), 0))
    except (PdfError, zlib.error, KeyError, ValueError, RecursionError):
        return ""
    return "\n".join(texts)


def _pages(doc: _Doc) -> list[_Obj]:
    """Pages in reading order (the page tree's /Kids), falling back to object order."""
    found = [o for o in doc.objs.values() if re.search(rb"/Type\s*/Page(?![s\w])", o.head)]
    cat = next((o for o in doc.objs.values() if re.search(rb"/Type\s*/Catalog", o.head)), None)
    root = doc.ref(cat.head, b"Pages") if cat else None
    ordered: list[_Obj] = []
    seen: set[int] = set()

    def walk(num: int, depth: int) -> None:
        o = doc.objs.get(num)
        if o is None or num in seen or depth > 10:
            return
        seen.add(num)
        kids = re.search(rb"/Kids\s*\[([^\]]*)\]", o.head)
        if kids and re.search(rb"/Type\s*/Pages", o.head):
            for k, _ in re.findall(_REF_RE, kids.group(1)):
                walk(int(k), depth + 1)
        elif o in found:
            ordered.append(o)

    if root is not None:
        walk(root, 0)
    return ordered if len(ordered) == len(found) else sorted(found, key=lambda o: o.num)

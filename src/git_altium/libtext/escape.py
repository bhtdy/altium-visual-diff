"""Escaping and hex-row helpers shared by the text format modules."""
from __future__ import annotations

import re


def esc_bytes(b: bytes, extra: str = "") -> str:
    out = []
    for ch in b.decode("utf-8", errors="surrogateescape"):
        o = ord(ch)
        if 0xDC80 <= o <= 0xDCFF:
            out.append("\\x%02x" % (o - 0xDC00))
        elif ch == "\\":
            out.append("\\\\")
        elif o < 0x20 or o == 0x7F or ch in extra:
            out.append("\\x%02x" % o)
        elif o > 0x7F and not ch.isprintable():
            out.append("".join("\\x%02x" % x for x in ch.encode("utf-8")))
        else:
            out.append(ch)
    s = "".join(out)
    if s.endswith(" "):
        s = s[:-1] + "\\x20"
    return s


def esc_token(b: bytes) -> str:
    """Like esc_bytes, but a leading ';' is escaped because ';' starts a comment line."""
    s = esc_bytes(b)
    return "\\x3b" + s[1:] if s.startswith(";") else s


_ESC = re.compile(r"\\(\\|x[0-9a-fA-F]{2})")


def unesc(s: str) -> bytes:
    out = bytearray()
    pos = 0
    for m in _ESC.finditer(s):
        out += s[pos : m.start()].encode("utf-8", "surrogatepass")
        tok = m.group(1)
        out += b"\\" if tok == "\\" else bytes([int(tok[1:], 16)])
        pos = m.end()
    out += s[pos:].encode("utf-8", "surrogatepass")
    return bytes(out)


def qname(name: str) -> str:
    """Quoted, escaped form of a directory entry name."""
    return '"' + esc_bytes(name.encode("utf-8", "surrogatepass"), '"') + '"'


def unqname(tok: str) -> str:
    if len(tok) < 2 or tok[0] != '"' or tok[-1] != '"':
        raise ValueError("bad quoted name %r" % tok)
    return unesc(tok[1:-1]).decode("utf-8", "surrogatepass")


def hex_rows(data: bytes, base: int = 0) -> list[str]:
    rows = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        hx = chunk.hex(" ").ljust(47)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        rows.append("%08x  %s  |%s|" % (base + off, hx, asc))
    return rows


def parse_hex_rows(lines: list[str]) -> bytes:
    out = bytearray()
    for ln in lines:
        if not ln or ln.startswith(";"):
            continue
        out += bytes.fromhex(ln[10:57])  # fixed columns, see hex_rows
    return bytes(out)


_CSV_UNITS = re.compile(rb"(?:ENCODEDTEXT\d+|UNICODE__\w+|IDENTIFIER|VER\d+|FWDMSG\d+|BKMSG\d+)=(\d+(?:,\d+)*)")


def token_note(tok: bytes) -> str | None:
    """Readable text for the comma separated UTF-16 code unit values Altium stores in some keys."""
    m = _CSV_UNITS.fullmatch(tok)
    if not m:
        return None
    try:
        units = [int(x) for x in m.group(1).split(b",")]
        text = b"".join(u.to_bytes(2, "little") for u in units).decode("utf-16-le")
    except (OverflowError, UnicodeDecodeError):
        return None
    return '"%s"' % esc_bytes(text.encode("utf-8", "surrogatepass"))

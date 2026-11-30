"""Lossless, human readable text form for the binary streams of Altium .SchLib / .PcbLib files.

A stream is tokenised into items (u32, byte, length prefixed block, ...) which are rendered as text.
Decoding is grammar free: items are simply serialised back, so any stream the encoder can tokenise
round-trips. Fixed layout records are shown field by field (see schema.py); anything not understood
degrades to hex rows, never to data loss.

Column 0 starts an item, body lines are indented by two spaces. Lines starting with ';' are comments.

    u32 7
    blk pstr
      RC0603
    byte 02  ; #0 Pad
    blk rec pad.main
      layer = Top Layer
      x = 60mil  ; 1.524mm
    blk text  ; Component
      RECORD=1
      LibReference=0R_0603
"""
from __future__ import annotations

import re
import struct
import uuid
import zlib

from . import schema
from .escape import esc_bytes, esc_token, hex_rows, parse_hex_rows, qname, token_note, unesc, unqname  # noqa: F401


class TextFormatError(Exception):
    pass


class GrammarError(Exception):
    pass


def zlib_level(data: bytes) -> tuple[int, bytes] | None:
    """(level, decompressed) when `data` is a zlib stream that can be recreated bit for bit."""
    if len(data) < 6 or data[0] != 0x78 or data[1] not in (0x01, 0x5E, 0x9C, 0xDA):
        return None
    d = zlib.decompressobj()
    try:
        raw = d.decompress(data)
    except zlib.error:
        return None
    if not d.eof or d.unused_data:
        return None
    for level in (6, 9, 1, 5, 4, 3, 2, 7, 8, 0, -1):
        if zlib.compress(raw, level) == data:
            return level, raw
    return None


# ----------------------------------------------------------------------------- block payload kinds

Item = tuple


def _printable(b: bytes, allow=(9,)) -> bool:
    return all(x >= 0x20 or x in allow for x in b)


def _is_text(p: bytes) -> bool:
    return p[:1] == b"|" and _printable(p[1:-1] if p.endswith(b"\0") else p[1:], (9, 10, 13))


def _is_props(p: bytes) -> bool:
    return p.endswith(b"\0") and p[:1] != b"|" and _printable(p[:-1]) and (len(p) == 1 or b"=" in p)


def _is_crlf(p: bytes) -> bool:
    q = p[:-1] if p.endswith(b"\0") else p
    return b"\r\n" in q and _printable(q, (9, 10, 13))


def _utf16(p: bytes) -> str | None:
    if len(p) < 2 or len(p) % 2:
        return None
    try:
        s = p.decode("utf-16-le")
    except UnicodeDecodeError:
        return None
    s2 = s.rstrip("\0")
    return s if s2 and s2.isprintable() else None


def _group(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Split `name = value` lines with indented continuation lines."""
    groups: list[tuple[str, list[str]]] = []
    for ln in lines:
        if ln.startswith(" ") or (ln == "" and groups):
            groups[-1][1].append(ln[2:])
        elif ln and not ln.startswith(";"):
            groups.append((ln, []))
    return groups


def _kv(head: str) -> tuple[str, str]:
    name, sep, rest = head.partition(" =")
    if not sep:
        raise TextFormatError("bad line %r" % head)
    return name, rest[1:] if rest.startswith(" ") else rest


def _textdata_lines(raw: bytes) -> list[str] | None:
    """PinTextData: custom text placement/font of the pin name, then of the designator."""
    out, o = [], 0
    for who in ("name", "designator"):
        if o >= len(raw):
            return None
        f = raw[o]
        o += 1
        notes = ["position " + ("custom" if f & 1 else "default")]
        if f & 1:
            notes.append("rotation anchor " + ("component" if f & 2 else "pin"))
            notes.append("rotation %d" % (((f >> 2) & 3) * 90))
        notes.append("font " + ("custom" if f & 0x10 else "default"))
        out.append("%s.flags = 0x%02x  ; %s" % (who, f, ", ".join(notes)))
        if f & 1:
            if o + 4 > len(raw):
                return None
            out.append("%s.margin = %d" % (who, struct.unpack_from("<i", raw, o)[0]))
            o += 4
        if f & 0x10:
            if o + 6 > len(raw):
                return None
            fid, color = struct.unpack_from("<hI", raw, o)
            out.append("%s.font_id = %d" % (who, fid))
            out.append("%s.color = 0x%06x" % (who, color))
            o += 6
    return out if o == len(raw) else None


def _val(line: str) -> int:
    return int(line.split("  ; ", 1)[0].partition(" = ")[2], 0)


def _textdata_bytes(extra: list[str]) -> bytes:
    out = bytearray()
    for ln in extra:
        key = ln.partition(" = ")[0].rpartition(".")[2]
        v = _val(ln)
        if key == "flags":
            out.append(v)
        elif key == "margin":
            out += struct.pack("<i", v)
        elif key == "font_id":
            out += struct.pack("<h", v)
        elif key == "color":
            out += struct.pack("<I", v)
    return bytes(out)


def pin_encode(p: bytes, kind: str | None = None) -> list[str] | None:
    """Pin side data record: D0, index string, u32 length, zlib stream. `kind` is the stream name."""
    if len(p) < 7 or p[0] != 0xD0:
        return None
    n = p[1]
    if len(p) < 6 + n:
        return None
    idx, zlen, z = p[2 : 2 + n], struct.unpack_from("<I", p, 2 + n)[0], p[6 + n :]
    zl = zlib_level(z) if zlen == len(z) else None
    if not zl:
        return None
    level, raw = zl
    lines = ["index = " + esc_bytes(idx), "zlib = %d" % level]
    if kind == "PinFrac" and len(raw) == 12:
        lines.append("inner = frac")
        for name, v in zip(("x_fraction", "y_fraction", "length_fraction"), struct.unpack("<3i", raw)):
            lines.append("  %s = %d  ; %s mil" % (name, v, schema.coord_text(v)))
    elif kind == "PinDesc" and len(raw) >= 4 and struct.unpack_from("<I", raw)[0] == len(raw) - 4:
        lines += ["inner = ascii", "  " + esc_bytes(raw[4:])]
    elif kind == "PinTextData" and _textdata_lines(raw) is not None:
        lines.append("inner = textdata")
        lines.extend("  " + ln for ln in _textdata_lines(raw))
    elif len(raw) >= 4 and struct.unpack_from("<I", raw)[0] == len(raw) - 4 and (len(raw) - 4) % 2 == 0:
        text = raw[4:].decode("utf-16-le")
        lines.append("inner = utf16")
        lines.extend("  " + esc_token(t.encode("utf-8", "surrogatepass")) for t in text.split("|"))
    elif len(raw) == 12:
        lines += ["inner = i32", "  " + " ".join(str(x) for x in struct.unpack("<3i", raw))]
    else:
        lines.append("inner = hex")
        lines.extend("  " + r for r in hex_rows(raw))
    return lines


def pin_decode(lines: list[str]) -> bytes:
    idx = level = raw = None
    for head, extra in _group(lines):
        name, value = _kv(head)
        if name == "index":
            idx = unesc(value)
        elif name == "zlib":
            level = int(value)
        elif name == "inner":
            if value == "utf16":
                text = "|".join(unesc(x).decode("utf-8", "surrogatepass") for x in extra if not x.startswith(";"))
                body = text.encode("utf-16-le")
                raw = struct.pack("<I", len(body)) + body
            elif value == "i32":
                raw = struct.pack("<3i", *[int(x) for x in extra[0].split()])
            elif value == "frac":
                raw = struct.pack("<3i", *[_val(x) for x in extra])
            elif value == "ascii":
                s = unesc(extra[0] if extra else "")
                raw = struct.pack("<I", len(s)) + s
            elif value == "textdata":
                raw = _textdata_bytes(extra)
            else:
                raw = parse_hex_rows(extra)
    z = zlib.compress(raw, level)
    return bytes([0xD0, len(idx)]) + idx + struct.pack("<I", len(z)) + z


def _try(fn, payload: bytes, back) -> list[str] | None:
    try:
        lines = fn(payload)
        if lines is not None and back(lines) == payload:
            return lines
    except Exception:  # noqa: BLE001 - any decoding problem just means "show as hex"
        pass
    return None


def make_blk(payload: bytes, flag: int = 0, hint: str = "auto") -> Item:
    """('blk', kind, flag, payload, arg, note); a hint may carry a header comment after '|'."""
    hint, _, note = hint.partition("|")
    note = note or None
    if not payload:
        return ("blk", "empty", flag, payload, None, note)
    if hint.startswith("rec:"):
        sch = schema.SCHEMAS[hint[4:]]
        lines = _try(sch.encode, payload, sch.decode)
        return ("blk", "rec", flag, payload, (hint[4:], lines), note) if lines is not None else ("blk", "hex", flag, payload, None, note)
    if hint.startswith("pin:"):
        kind = hint[4:]
        hint = "auto"
        lines = _try(lambda p: pin_encode(p, kind), payload, pin_decode) if flag == 1 else None
        if lines is not None:
            return ("blk", "pin", flag, payload, lines, note)
    if hint == "auto" and flag == 1:
        if payload[:1] == b"\x02":
            sch = schema.SCHEMAS["schpin"]
            lines = _try(sch.encode, payload, sch.decode)
            if lines is not None:
                return ("blk", "rec", flag, payload, ("schpin", lines), "Pin")
        lines = _try(pin_encode, payload, pin_decode)
        if lines is not None:
            return ("blk", "pin", flag, payload, lines, note)
    if hint in ("auto", "text") and _is_text(payload):
        m = re.match(rb"\|RECORD=(\d+)", payload)
        if m and not note:
            n = int(m.group(1))
            note = schema.SCH_RECORDS.get(n, "record %d" % n)
        return ("blk", "text", flag, payload, None, note)
    if hint == "auto":
        if _is_props(payload):
            return ("blk", "props", flag, payload, None, note)
        if _is_crlf(payload):
            return ("blk", "crlf", flag, payload, None, note)
    if hint in ("auto", "pstr") and len(payload) > (1 if hint == "auto" else 0) and payload[0] == len(payload) - 1 and _printable(payload[1:], (9, 10, 13)):
        return ("blk", "pstr", flag, payload, None, note)
    if hint == "auto" and _utf16(payload) is not None:
        return ("blk", "utf16", flag, payload, None, note)
    return ("blk", "hex", flag, payload, None, note)


def _token_lines(tokens: list[bytes]) -> list[str]:
    out = []
    for t in tokens:
        out.append("  " + esc_token(t))
        note = token_note(t)
        if note:
            out.append("  ; " + note)
    return out


def render_items(items: list[Item]) -> list[str]:
    out: list[str] = []
    for it in items:
        k = it[0]
        if k == "u32":
            out.append("u32 " + " ".join(str(v) for v in it[1:]))
        elif k == "byte":
            out.append("byte %02x" % it[1] + ("  ; " + it[2] if len(it) > 2 and it[2] else ""))
        elif k == "f64":
            out.append("f64 " + repr(it[1]))
        elif k == "dstr":
            out.append("dstr")
            out.append("  " + esc_bytes(it[1]))
        elif k == "pguid":
            _, kind, ordinal, guid = it
            name = PGUID_KINDS.get(kind)
            out.append("pguid %d %d {%s}" % (kind, ordinal, str(uuid.UUID(bytes_le=guid)).upper()) + ("  ; " + name if name else ""))
        elif k == "raw":
            out.append("raw")
            out.extend("  " + r for r in hex_rows(it[1]))
        elif k == "font":
            _, hdr, level, ttf = it
            out.append("font hdr=%s zlib=%d  ; TrueType file, stored compressed in the library" % (hdr.hex("-") or "-", level))
            out.extend("  " + r for r in hex_rows(ttf))
        elif k == "blk":
            _, kind, flag, payload, arg, note = it
            head = "blk " + (kind if kind != "rec" else "rec " + arg[0])
            if flag:
                head += " flag=%d" % flag
            nonul = kind == "text" and not payload.endswith(b"\0")
            if nonul:
                head += " nonul"
            if kind == "crlf" and payload.endswith(b"\0"):
                head += " nul"
            if note:
                head += "  ; " + note
            if kind == "text":
                inner = payload[1:] if nonul else payload[1:-1]
                out.append(head)
                out.extend(_token_lines(inner.split(b"|")))
            elif kind == "props":
                out.append(head)
                out.extend(_token_lines(payload[:-1].split(b"|")))
            elif kind == "crlf":
                out.append(head)
                out.extend(_token_lines((payload[:-1] if payload.endswith(b"\0") else payload).split(b"\r\n")))
            elif kind == "pstr":
                out.append(head)
                out.append("  " + esc_bytes(payload[1:]))
            elif kind == "utf16":
                out.append(head)
                out.append("  " + esc_bytes(payload.decode("utf-16-le").encode("utf-8", "surrogatepass")))
            elif kind == "rec":
                out.append(head)
                out.extend(("  " + ln) if ln else "" for ln in arg[1])
            elif kind == "pin":
                out.append(head)
                out.extend(("  " + ln) if ln else "" for ln in arg)
            else:
                out.append(head)
                out.extend("  " + r for r in hex_rows(payload))
        else:
            raise ValueError(k)
    return out


def parse_items(lines: list[str]) -> bytes:
    out = bytearray()
    i, n = 0, len(lines)
    while i < n:
        head = lines[i]
        i += 1
        if head == "":
            continue
        head = head.split("  ; ", 1)[0]
        parts = head.split()
        kind = parts[0]
        j = i
        while j < n and (lines[j] == "" or lines[j].startswith("  ")):
            j += 1
        body = [ln[2:] for ln in lines[i:j]]
        i = j
        if kind == "u32":
            out += b"".join(struct.pack("<I", int(v)) for v in parts[1:])
        elif kind == "byte":
            out.append(int(parts[1], 16))
        elif kind == "f64":
            out += struct.pack("<d", float(parts[1]))
        elif kind == "dstr":
            s = unesc(body[0] if body else "")
            out += struct.pack("<I", len(s)) + bytes([len(s)]) + s
        elif kind == "pguid":
            out += struct.pack("<II", int(parts[1]), int(parts[2])) + uuid.UUID(parts[3].strip("{}")).bytes_le
        elif kind == "raw":
            out += parse_hex_rows(body)
        elif kind == "font":
            level = int(parts[2].partition("=")[2])
            z = zlib.compress(parse_hex_rows(body), level)
            out += bytes.fromhex(parts[1].partition("=")[2].replace("-", "")) + struct.pack("<I", len(z)) + z
        elif kind == "blk":
            btype = parts[1]
            flag, nonul = 0, False
            for a in parts[2:]:
                if a.startswith("flag="):
                    flag = int(a[5:])
                elif a == "nonul":
                    nonul = True
            toks = [unesc(t) for t in body if not t.startswith(";")]
            if btype == "text":
                payload = b"|" + b"|".join(toks) + (b"" if nonul else b"\0")
            elif btype == "props":
                payload = b"|".join(toks) + b"\0"
            elif btype == "crlf":
                payload = b"\r\n".join(toks) + (b"\0" if "nul" in parts[2:] else b"")
            elif btype == "pstr":
                s = unesc(body[0] if body else "")
                payload = bytes([len(s)]) + s
            elif btype == "utf16":
                payload = unesc(body[0] if body else "").decode("utf-8", "surrogatepass").encode("utf-16-le")
            elif btype == "rec":
                payload = schema.SCHEMAS[parts[2]].decode(body)
                flag = _flag(parts[3:])
            elif btype == "pin":
                payload = pin_decode(body)
            elif btype == "hex":
                payload = parse_hex_rows(body)
            elif btype == "empty":
                payload = b""
            else:
                raise TextFormatError("unknown block kind %r" % btype)
            if len(payload) > 0xFFFFFF:
                raise TextFormatError("block too large")
            out += struct.pack("<I", len(payload) | (flag << 24)) + payload
        else:
            raise TextFormatError("unknown item %r" % kind)
    return bytes(out)


def _flag(attrs: list[str]) -> int:
    for a in attrs:
        if a.startswith("flag="):
            return int(a[5:])
    return 0


# ----------------------------------------------------------------------------- grammars


class _Reader:
    def __init__(self, d: bytes):
        self.d, self.p = d, 0

    def eof(self) -> bool:
        return self.p >= len(self.d)

    def u32(self) -> int:
        if self.p + 4 > len(self.d):
            raise GrammarError("short u32")
        v = struct.unpack_from("<I", self.d, self.p)[0]
        self.p += 4
        return v

    def byte(self) -> int:
        if self.p >= len(self.d):
            raise GrammarError("short byte")
        b = self.d[self.p]
        self.p += 1
        return b

    def take(self, n: int) -> bytes:
        if self.p + n > len(self.d):
            raise GrammarError("short read")
        b = self.d[self.p : self.p + n]
        self.p += n
        return b

    def blk(self) -> tuple[int, bytes]:
        w = self.u32()
        n, flag = w & 0xFFFFFF, w >> 24
        return flag, self.take(n)


PIN_STREAMS = ("PinFrac", "PinDesc", "PinTextData")


def g_blocks(d: bytes, lead_u32: bool = False, pin_kind: str | None = None) -> list[Item]:
    r = _Reader(d)
    items: list[Item] = []
    if lead_u32:
        items.append(("u32", r.u32()))
    while not r.eof():
        flag, payload = r.blk()
        items.append(make_blk(payload, flag, "pin:" + pin_kind if pin_kind else "auto"))
    return items


def g_u32(d: bytes) -> list[Item]:
    if len(d) != 4:
        raise GrammarError("not a u32")
    return [("u32", struct.unpack("<I", d)[0])]


def g_library_data(d: bytes) -> list[Item]:
    r = _Reader(d)
    flag, payload = r.blk()
    items = [make_blk(payload, flag, "text")]
    count = r.u32()
    items.append(("u32", count))
    for _ in range(count):
        flag, payload = r.blk()
        items.append(make_blk(payload, flag, "pstr"))
    if not r.eof():
        raise GrammarError("trailing data")
    return items


def g_pcb_fileheader(d: bytes) -> list[Item]:
    r = _Reader(d)

    def dstr() -> Item:
        n = r.u32()
        if r.byte() != n:
            raise GrammarError("length mismatch")
        return ("dstr", r.take(n))

    items = [dstr(), ("f64", struct.unpack("<d", r.take(8))[0]), dstr()]
    if not r.eof():
        raise GrammarError("trailing data")
    return items


PGUID_KINDS = {1: "arc", 2: "pad", 3: "via", 4: "track", 5: "text", 6: "fill", 85: "footprint", 89: "region", 90: "component body"}


def g_pguids(d: bytes) -> list[Item]:
    if not d or len(d) % 24:
        raise GrammarError("not 24 byte records")
    return [("pguid",) + struct.unpack_from("<II", d, o) + (d[o + 8 : o + 24],) for o in range(0, len(d), 24)]


def g_layerkind(d: bytes) -> list[Item]:
    r = _Reader(d)
    flag, payload = r.blk()
    items: list[Item] = [make_blk(payload, flag), ("u32", r.u32())]
    count = r.u32()
    items.append(("u32", count))
    for _ in range(count):
        items.append(("u32", r.u32(), r.u32()))
    if not r.eof():
        raise GrammarError("trailing data")
    return items


def g_fonts(d: bytes) -> list[Item]:
    r = _Reader(d)
    count = r.u32()
    items: list[Item] = [("u32", count)]
    for _ in range(count):
        for _ in range(3):
            flag, payload = r.blk()
            items.append(make_blk(payload, flag))
        # a few header bytes, u32 compressed length, zlib stream
        q = next((q for q in range(r.p + 5, r.p + 9) if d[q : q + 2] in (b"\x78\x9c", b"\x78\xda", b"\x78\x01")), None)
        if q is None:
            raise GrammarError("no font data")
        zlen = struct.unpack_from("<I", d, q - 4)[0]
        zl = zlib_level(d[q : q + zlen])
        if zl is None:
            raise GrammarError("font data not reproducible")
        items.append(("font", d[r.p : q - 4], zl[0], zl[1]))
        r.p = q + zlen
    if not r.eof():
        items.append(("raw", d[r.p :]))
    return items


# PCB primitive record types: (name, block kinds)
PRIMS = {
    1: ("Arc", ["rec:arc"]),
    2: ("Pad", ["pstr|designator", "rec:pad.reserved", "pstr|marker", "rec:pad.reserved", "rec:pad.main", "rec:pad.size"]),
    3: ("Via", ["rec:via"]),
    4: ("Track", ["rec:track"]),
    5: ("Text", ["rec:text", "pstr|text"]),
    6: ("Fill", ["rec:fill"]),
    11: ("Region", ["rec:region"]),
    12: ("ComponentBody", ["rec:body"]),
}


def g_footprint(d: bytes) -> list[Item]:
    r = _Reader(d)
    flag, payload = r.blk()
    items = [make_blk(payload, flag, "pstr|footprint name")]
    if items[0][1] != "pstr":
        raise GrammarError("no footprint name")
    index = 0
    while not r.eof():
        t = r.byte()
        if t not in PRIMS:
            raise GrammarError("unknown primitive type %d" % t)
        name, hints = PRIMS[t]
        blocks = [r.blk() for _ in hints]
        label = "#%d %s" % (index, name)
        main = blocks[4 if t == 2 else 0][1]
        if main:
            label += " on " + schema.LAYER.names.get(main[0], "layer %d" % main[0])
        if t in (2, 5) and len(blocks[t == 5][1]) > 1:
            label += ' "%s"' % esc_bytes(blocks[t == 5][1][1:])
        items.append(("byte", t, label))
        for h, (flag, payload) in zip(hints, blocks):
            items.append(make_blk(payload, flag, h))
        index += 1
    return items


def pick_grammars(path: str):
    leaf = path.rsplit("/", 1)[-1]
    gs = []
    if path == "Library/Data":
        gs.append(g_library_data)
    elif path == "FileHeader":
        gs.append(g_pcb_fileheader)
    elif path.endswith("/PrimitiveGuids/Data"):
        gs.append(g_pguids)
    elif leaf == "EmbeddedFonts":
        gs.append(g_fonts)
    elif path == "Library/LayerKindMapping/Data":
        gs.append(g_layerkind)
    elif leaf == "Data" and path.count("/") == 1:
        gs.append(g_footprint)
    if leaf in PIN_STREAMS:
        gs.append(lambda d: g_blocks(d, False, leaf))
    gs.append(g_u32)
    gs.append(g_blocks)
    gs.append(lambda d: g_blocks(d, True))
    return gs


def encode_stream(path: str, data: bytes) -> list[str]:
    """Return text lines that parse_items() turns back into exactly `data`."""
    if data:
        for g in pick_grammars(path):
            try:
                items = g(data)
            except (GrammarError, struct.error):
                continue
            lines = render_items(items)
            if parse_items(lines) == data:
                return lines
    return render_items([("raw", data)])


def decode_stream(lines: list[str]) -> bytes:
    return parse_items(lines)

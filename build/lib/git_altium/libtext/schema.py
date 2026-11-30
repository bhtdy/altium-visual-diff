"""Field level decoding of Altium's fixed layout binary records.

A schema turns a binary record into `name = value` lines and back. Bytes the schema does not know
about are kept as `unknown@offset = <hex>` lines, so decoding is always lossless. Anything that does
not round trip exactly is rejected by the caller and stored as hex instead.
"""
from __future__ import annotations

import struct
import uuid
from decimal import Decimal

from .escape import esc_bytes, esc_token, token_note, unesc


class FieldError(Exception):
    pass


class T:
    """A field type. `render` gets the field's bytes and returns (value, comment, continuation lines)."""

    size: int | None = None
    commented = False

    def size_at(self, b: bytes, o: int) -> int:
        return self.size

    def render(self, raw: bytes) -> tuple[str, str | None, list[str]]:
        raise NotImplementedError

    def parse(self, value: str, extra: list[str]) -> bytes:
        raise NotImplementedError


class Int(T):
    def __init__(self, fmt: str):
        self.fmt = "<" + fmt
        self.size = struct.calcsize(self.fmt)

    def render(self, raw):
        return str(struct.unpack(self.fmt, raw)[0]), None, []

    def parse(self, value, extra):
        return struct.pack(self.fmt, int(value, 0))


class Enum(T):
    def __init__(self, base: Int, names: dict[int, str]):
        self.base, self.size, self.names = base, base.size, names
        self.rev = {v: k for k, v in names.items()}

    def render(self, raw):
        v = int(self.base.render(raw)[0])
        return self.names.get(v, str(v)), None, []

    def parse(self, value, extra):
        return self.base.parse(str(self.rev[value]) if value in self.rev else value, [])


class Bool(T):
    size = 1

    def render(self, raw):
        return {0: "false", 1: "true"}.get(raw[0], str(raw[0])), None, []

    def parse(self, value, extra):
        return bytes([{"false": 0, "true": 1}[value] if value in ("false", "true") else int(value)])


def coord_text(v: int) -> str:
    """1/10000 mil integer -> exact decimal mil text."""
    i, f = divmod(abs(v), 10000)
    s = str(i) + ("." + ("%04d" % f).rstrip("0") if f else "")
    return ("-" if v < 0 else "") + s


def parse_coord(s: str) -> int:
    s = s.strip()
    if s.endswith("mm"):
        return int((Decimal(s[:-2]) * 10000 / Decimal("0.0254")).to_integral_value())
    d = Decimal(s[:-3] if s.endswith("mil") else s) * 10000
    if d != d.to_integral_value():
        raise FieldError("coordinate %r is finer than 1/10000 mil" % s)
    return int(d)


def mm_text(v: int) -> str:
    d = (Decimal(v) * 254 / 10**8).quantize(Decimal("0.000001"))
    s = format(d, "f").rstrip("0").rstrip(".")
    return (s if s not in ("", "-0") else "0") + "mm"


class Coord(T):
    """Signed 32 bit length in 1/10000 mil."""

    size = 4
    commented = True

    def render(self, raw):
        v = struct.unpack("<i", raw)[0]
        return coord_text(v) + "mil", mm_text(v), []

    def parse(self, value, extra):
        return struct.pack("<i", parse_coord(value))


class Tol(Coord):
    def render(self, raw):
        if struct.unpack("<i", raw)[0] == 0x7FFFFFFF:
            return "unset", None, []
        return super().render(raw)

    def parse(self, value, extra):
        return struct.pack("<i", 0x7FFFFFFF) if value == "unset" else super().parse(value, extra)


class Idx16(T):
    size = 2

    def render(self, raw):
        v = struct.unpack("<H", raw)[0]
        return "none" if v == 0xFFFF else str(v), None, []

    def parse(self, value, extra):
        return struct.pack("<H", 0xFFFF if value == "none" else int(value))


FLAG_BITS = [(0x1, "selected"), (0x2, "polygon-outline"), (0x8, "user-routed"), (0x20, "tenting-top"),
             (0x40, "tenting-bottom"), (0x80, "testpoint-top"), (0x100, "testpoint-bottom"), (0x200, "keepout")]


class Flags16(T):
    size = 2
    commented = True

    def render(self, raw):
        v = struct.unpack("<H", raw)[0]
        names = ["unlocked" if v & 4 else "locked"] + [n for bit, n in FLAG_BITS if v & bit]
        return "0x%04x" % v, " ".join(names), []

    def parse(self, value, extra):
        return struct.pack("<H", int(value, 0))


class HexInt(T):
    def __init__(self, fmt: str):
        self.fmt = "<" + fmt
        self.size = struct.calcsize(self.fmt)

    def render(self, raw):
        return "0x%0*x" % (self.size * 2, struct.unpack(self.fmt, raw)[0]), None, []

    def parse(self, value, extra):
        return struct.pack(self.fmt, int(value, 0))


class Hex(T):
    def __init__(self, n: int | None = None):
        self.size = n

    def render(self, raw):
        return raw.hex(" "), None, []

    def parse(self, value, extra):
        return bytes.fromhex(value)


class F64(T):
    size = 8

    def render(self, raw):
        return repr(struct.unpack("<d", raw)[0]), None, []

    def parse(self, value, extra):
        return struct.pack("<d", float(value))


class Guid(T):
    size = 16

    def render(self, raw):
        return "{%s}" % str(uuid.UUID(bytes_le=bytes(raw))).upper(), None, []

    def parse(self, value, extra):
        return uuid.UUID(value.strip("{}")).bytes_le


class Utf16z(T):
    """Fixed size UTF-16LE, NUL terminated. Bytes after the terminator are kept after ' ~ ' when not zero."""

    def __init__(self, n: int):
        self.size = n

    def render(self, raw):
        for i in range(0, len(raw) - 1, 2):
            if raw[i : i + 2] == b"\0\0":
                text = raw[:i].decode("utf-16-le")
                pad = raw[i + 2 :]
                s = '"%s"' % esc_bytes(text.encode("utf-8", "surrogatepass"), '"')
                return s + (" ~ " + pad.hex(" ") if any(pad) else ""), None, []
        raise FieldError("unterminated string")

    def parse(self, value, extra):
        head, sep, pad = value.partition('" ~ ')
        text = head[1:] if sep else value[1:-1]
        body = unesc(text).decode("utf-8", "surrogatepass").encode("utf-16-le") + b"\0\0"
        body += bytes.fromhex(pad)
        if len(body) > self.size:
            raise FieldError("string too long")
        return body.ljust(self.size, b"\0")


class Array(T):
    """Fixed count of same-typed elements, run length encoded as `value*count`."""

    def __init__(self, elem: T, n: int):
        self.elem, self.n, self.size = elem, n, elem.size * n

    def render(self, raw):
        es = self.elem.size
        vals = [self.elem.render(raw[i * es : (i + 1) * es])[0] for i in range(self.n)]
        toks, i = [], 0
        while i < len(vals):
            j = i
            while j + 1 < len(vals) and vals[j + 1] == vals[i]:
                j += 1
            toks.append(vals[i] + ("*%d" % (j - i + 1) if j > i else ""))
            i = j + 1
        return " ".join(toks), None, []

    def parse(self, value, extra):
        out = b""
        for tok in value.split():
            v, star, cnt = tok.rpartition("*")
            out += self.elem.parse(v if star else tok, []) * (int(cnt) if star else 1)
        if len(out) != self.size:
            raise FieldError("wrong element count")
        return out


class Pstr(T):
    """Pascal string: length byte then bytes."""

    def size_at(self, b, o):
        return 1 + b[o]

    def render(self, raw):
        return esc_bytes(raw[1:]), None, []

    def parse(self, value, extra):
        s = unesc(value)
        if len(s) > 255:
            raise FieldError("string too long")
        return bytes([len(s)]) + s


class Params(T):
    """u32 length then `KEY=VALUE|KEY=VALUE` text, normally NUL terminated; one token per line."""

    def size_at(self, b, o):
        n = struct.unpack_from("<I", b, o)[0]
        if o + 4 + n > len(b):
            raise ValueError("params overrun")
        return 4 + n

    def render(self, raw):
        body = raw[4:]
        nul = body.endswith(b"\0")
        extra = []
        for tok in (body[:-1] if nul else body).split(b"|"):
            extra.append("  " + esc_token(tok))
            note = token_note(tok)
            if note:
                extra.append("  ; " + note)
        return "" if nul else "nonul", None, extra

    def parse(self, value, extra):
        toks = [unesc(x) for x in extra if not x.startswith(";")]
        body = b"|".join(toks) + (b"" if value == "nonul" else b"\0")
        return struct.pack("<I", len(body)) + body


def _points_text(vals: list[float]) -> tuple[bool, list[str]]:
    """Whole-unit doubles are shown as exact mil text, anything else as raw doubles."""
    if all(v == v and abs(v) < 2**52 and v == int(v) for v in vals):
        return True, [coord_text(int(v)) for v in vals]
    return False, [repr(v) for v in vals]


def _points_parse(toks: list[str], mil: bool) -> list[float]:
    return [float(Decimal(t) * 10000) if mil else float(t) for t in toks]


class Points(T):
    """u32 count then (f64 x, f64 y) pairs, in internal units."""

    def size_at(self, b, o):
        n = struct.unpack_from("<I", b, o)[0]
        if o + 4 + 16 * n > len(b):
            raise ValueError("points overrun")
        return 4 + 16 * n

    def render(self, raw):
        n = struct.unpack_from("<I", raw)[0]
        vals = list(struct.unpack_from("<%dd" % (2 * n), raw, 4))
        mil, txt = _points_text(vals)
        extra = ["  %s %s" % (txt[2 * i], txt[2 * i + 1]) for i in range(n)]
        return "%d vertices%s" % (n, " (mil)" if mil else " (raw units)"), None, extra

    def parse(self, value, extra):
        pts = [x for x in extra if x and not x.startswith(";")]
        flat = [t for ln in pts for t in ln.split()]
        vals = _points_parse(flat, "(mil)" in value)
        return struct.pack("<I", len(pts)) + struct.pack("<%dd" % len(vals), *vals)


class Contours(T):
    """Repeated [u32 count][points] up to the end of the record (region holes)."""

    def size_at(self, b, o):
        p = o
        while p < len(b):
            n = struct.unpack_from("<I", b, p)[0]
            p += 4 + 16 * n
            if p > len(b):
                raise ValueError("contour overrun")
        return p - o

    def render(self, raw):
        contours, p = [], 0
        while p < len(raw):
            n = struct.unpack_from("<I", raw, p)[0]
            contours.append(list(struct.unpack_from("<%dd" % (2 * n), raw, p + 4)))
            p += 4 + 16 * n
        mil, _ = _points_text([v for c in contours for v in c])
        extra = []
        for c in contours:
            _, txt = _points_text(c) if mil else (False, [repr(v) for v in c])
            extra.append("  contour %d" % (len(c) // 2))
            extra.extend("  %s %s" % (txt[2 * i], txt[2 * i + 1]) for i in range(len(c) // 2))
        return "%d contours%s" % (len(contours), " (mil)" if mil else " (raw units)"), None, extra

    def parse(self, value, extra):
        out, cur = b"", None
        mil = "(mil)" in value
        for ln in extra:
            if ln.startswith("contour "):
                if cur is not None:
                    out += struct.pack("<I", len(cur) // 2) + struct.pack("<%dd" % len(cur), *cur)
                cur = []
            elif ln and not ln.startswith(";"):
                cur += _points_parse(ln.split(), mil)
        if cur is not None:
            out += struct.pack("<I", len(cur) // 2) + struct.pack("<%dd" % len(cur), *cur)
        return out


# ----------------------------------------------------------------------------- schema driver


class Schema:
    def __init__(self, fields, min_len: int = 0):
        self.fields = fields  # (offset or None for "next", name, type, condition on record length)
        self.min_len = min_len
        self.types = {f[1]: f[2] for f in fields}

    def encode(self, b: bytes) -> list[str] | None:
        n = len(b)
        if n < self.min_len:
            return None
        lines: list[str] = []
        pos = 0

        def gap(a: int, z: int) -> None:
            for s in range(a, z, 16):
                lines.append("unknown@%d = %s" % (s, b[s : min(s + 16, z)].hex(" ")))

        for off, name, t, cond in self.fields:
            if cond and not cond(n):
                continue
            o = pos if off is None else off
            if o < pos:
                continue
            try:
                sz = t.size_at(b, o)
            except (IndexError, ValueError, struct.error):
                if off is None:
                    break
                continue
            if sz is None or o + sz > n:
                if off is None:
                    break
                continue
            if sz == 0:
                continue
            if o > pos:
                gap(pos, o)
            value, comment, extra = t.render(b[o : o + sz])
            lines.append(name + " =" + (" " + value if value else "") + ("  ; " + comment if comment else ""))
            lines.extend(extra)
            pos = o + sz
        if pos < n:
            gap(pos, n)
        return lines

    def decode(self, lines: list[str]) -> bytes:
        groups: list[tuple[str, list[str]]] = []
        for ln in lines:
            if ln.startswith(" ") or (ln == "" and groups):
                groups[-1][1].append(ln[2:])
            elif ln and not ln.startswith(";"):
                groups.append((ln, []))
        out = bytearray()
        for head, extra in groups:
            name, sep, rest = head.partition(" =")
            if not sep:
                raise FieldError("bad field line %r" % head)
            value = rest[1:] if rest.startswith(" ") else rest
            if name.startswith("unknown@"):
                out += bytes.fromhex(value)
                continue
            t = self.types[name]
            if t.commented:
                value = value.split("  ; ", 1)[0]
            out += t.parse(value, extra)
        return bytes(out)


# ----------------------------------------------------------------------------- vocabularies

U8, U16, U32, I16, I32 = Int("B"), Int("H"), Int("I"), Int("h"), Int("i")


def _layer_names() -> dict[int, str]:
    names = {0: "No Layer", 1: "Top Layer", 32: "Bottom Layer", 33: "Top Overlay", 34: "Bottom Overlay", 35: "Top Paste",
             36: "Bottom Paste", 37: "Top Solder", 38: "Bottom Solder", 55: "Drill Guide", 56: "Keep-Out Layer",
             73: "Drill Drawing", 74: "Multi-Layer", 75: "Connect Layer", 76: "Background Layer", 77: "DRC Error Layer",
             78: "Highlight Layer", 79: "Grid Color 1", 80: "Grid Color 10", 81: "Pad Hole Layer", 82: "Via Hole Layer",
             83: "Top Pad Master", 84: "Bottom Pad Master", 85: "DRC Detail Layer"}
    for v in range(2, 32):
        names[v] = "Mid-Layer %d" % (v - 1)
    for v in range(39, 55):
        names[v] = "Internal Plane %d" % (v - 38)
    for v in range(57, 73):
        names[v] = "Mechanical %d" % (v - 56)
    return names


LAYER = Enum(U8, _layer_names())
SHAPE = Enum(U8, {1: "round", 2: "rectangular", 3: "octagonal", 9: "rounded-rectangle"})
STACK = Enum(U8, {0: "simple", 1: "top-middle-bottom", 2: "full-stack"})
CONNECT = Enum(U8, {0: "relief", 1: "direct", 2: "no-connect"})
CACHE = Enum(U8, {0: "invalid", 1: "valid", 2: "manual"})
HOLE = Enum(U8, {0: "round", 1: "square", 2: "slot"})
DRILL = Enum(U8, {0: "through", 1: "blind-buried-start", 2: "mid", 3: "end"})
FONT = Enum(U16, {1: "default", 2: "sans-serif", 3: "serif"})
TEXTKIND = Enum(U8, {0: "stroke", 1: "truetype", 2: "barcode"})
JUSTIFY = Enum(U8, {0: "manual", 1: "top-left", 2: "middle-left", 3: "bottom-left", 4: "top-centre", 5: "middle-centre",
                    6: "bottom-centre", 7: "top-right", 8: "middle-right", 9: "bottom-right"})
BARCODE = Enum(U8, {0: "code39", 1: "code128", 2: "qr", 3: "data-matrix"})
ELECTRICAL = Enum(U8, {0: "input", 1: "io", 2: "output", 3: "open-collector", 4: "passive", 5: "hi-z", 6: "open-emitter", 7: "power"})
COORD, TOL, BOOL, HEX8, HEX32 = Coord(), Tol(), Bool(), HexInt("B"), HexInt("I")


class PlaneMask(T):
    """u16 whose bit n stands for Internal Plane n+1."""

    size = 2
    commented = True

    def render(self, raw):
        v = struct.unpack("<H", raw)[0]
        planes = ["Internal Plane %d" % (n + 1) for n in range(16) if v >> n & 1]
        return "0x%04x" % v, ", ".join(planes) or "none", []

    def parse(self, value, extra):
        return struct.pack("<H", int(value, 0))


class PadStackEntries(T):
    """Per-layer entries (15 bytes each) at the end of a pad's size/shape block."""

    def size_at(self, b, o):
        count, stride = struct.unpack_from("<II", b, 628)
        if o != 636 or stride != 15 or o + 15 * count > len(b):
            raise ValueError("unexpected stack entry framing")
        return 15 * count

    def render(self, raw):
        extra = []
        for i in range(len(raw) // 15):
            e = raw[i * 15 : (i + 1) * 15]
            sx, sy = struct.unpack_from("<ii", e, 5)
            extra.append("  layer_code=%d flags=%s shape=%s size_x=%smil size_y=%smil corner_radius=%d trailing=%d" % (
                e[0], e[1:4].hex(), SHAPE.names.get(e[4], str(e[4])), coord_text(sx), coord_text(sy), e[13], e[14]))
        return "%d entries" % (len(raw) // 15), None, extra

    def parse(self, value, extra):
        out = b""
        for ln in extra:
            if not ln or ln.startswith(";"):
                continue
            kv = dict(tok.split("=", 1) for tok in ln.split())
            shape = SHAPE.rev[kv["shape"]] if kv["shape"] in SHAPE.rev else int(kv["shape"])
            out += (bytes([int(kv["layer_code"])]) + bytes.fromhex(kv["flags"]) + bytes([shape])
                    + struct.pack("<ii", parse_coord(kv["size_x"]), parse_coord(kv["size_y"]))
                    + bytes([int(kv["corner_radius"]), int(kv["trailing"])]))
        return out


class PinFlags(T):
    size = 1
    commented = True

    def render(self, raw):
        v = raw[0]
        names = [f"rotation={(v & 3) * 90}"] + [n for bit, n in ((4, "hidden"), (8, "show-name"), (0x10, "show-designator"),
                                                                    (0x20, "not-accessible"), (0x40, "graphically-locked"),
                                                                    (0x80, "owner-in-additional-list")) if v & bit]
        return "0x%02x" % v, " ".join(names), []

    def parse(self, value, extra):
        return bytes([int(value, 0)])


def F(off, name, t, cond=None):
    return (off, name, t, cond)


COMMON = [F(0, "layer", LAYER), F(1, "flags", Flags16()), F(3, "net", Idx16()), F(5, "polygon", Idx16()),
          F(7, "component", Idx16()), F(9, "reserved_9", Hex(4))]

_PAD_MAIN = COMMON + [
    F(13, "x", COORD), F(17, "y", COORD),
    F(21, "top_size_x", COORD), F(25, "top_size_y", COORD), F(29, "middle_size_x", COORD), F(33, "middle_size_y", COORD),
    F(37, "bottom_size_x", COORD), F(41, "bottom_size_y", COORD), F(45, "hole_size", COORD),
    F(49, "top_shape", SHAPE), F(50, "middle_shape", SHAPE), F(51, "bottom_shape", SHAPE),
    F(52, "rotation_degrees", F64()), F(60, "plated", BOOL), F(61, "daisy_chain", U8), F(62, "stack_mode", STACK),
    F(63, "gate_id", I32),
    F(67, "plane_connect_style", CONNECT), F(68, "thermal_conductor_width", COORD), F(72, "thermal_spoke_count", I16),
    F(74, "thermal_air_gap", COORD), F(78, "plane_relief_expansion", COORD), F(82, "plane_clearance", COORD),
    F(86, "paste_mask_expansion", COORD), F(90, "solder_mask_expansion", COORD), F(94, "plane_layers_mask", PlaneMask()),
    F(96, "connect_style_cache_state", CACHE), F(97, "conductor_width_cache_state", CACHE),
    F(98, "spoke_count_cache_state", CACHE), F(99, "air_gap_cache_state", CACHE),
    F(100, "relief_expansion_cache_state", CACHE), F(101, "paste_mask_cache_state", CACHE),
    F(102, "solder_mask_cache_state", CACHE), F(103, "plane_clearance_cache_state", CACHE),
    F(104, "plane_layers_cache_state", CACHE), F(105, "selection_memory_flags", HEX8), F(106, "union_index", U32),
    F(110, "jumper_id", I32),
    F(114, "v7_layer_id", HEX32), F(118, "assembly_testpoint_top", BOOL), F(119, "assembly_testpoint_bottom", BOOL),
    F(120, "solder_mask_back_enabled", BOOL), F(121, "solder_mask_back_expansion", COORD),
    F(125, "mask_from_hole_edge", BOOL),
    F(126, "template_link_guid_a", Guid()), F(142, "template_link_guid_b", Guid()), F(158, "pin_length", COORD),
    F(162, "hole_tolerance_positive", TOL), F(166, "hole_tolerance_negative", TOL), F(170, "unused_170", U8),
    F(171, "constant_true_171", BOOL), F(172, "format_marker", HEX8),
    F(176, "polygon_connect_count", I32), F(185, "reserved_marker", HEX8),
]
_PC = lambda n: n >= 228  # noqa: E731  pad carries a polygon-connect entry
_PAD_MAIN += [
    F(194, "polygon_connect_entry_size", I32, _PC), F(202, "polygon_connect_override", BOOL, _PC),
    F(203, "polygon_connect_style", CONNECT, _PC), F(204, "polygon_connect_air_gap", COORD, _PC),
    F(208, "polygon_connect_conductor_width", COORD, _PC), F(212, "polygon_connect_rotation", U8, _PC),
    F(213, "polygon_connect_conductors", U8, _PC), F(221, "polygon_connect_auto_conductors", BOOL, _PC),
    F(222, "polygon_connect_min_distance", COORD, _PC), F(226, "polygon_connect_min_distance_enabled", BOOL, _PC),
]

_TRACK = COMMON + [F(13, "x1", COORD), F(17, "y1", COORD), F(21, "x2", COORD), F(25, "y2", COORD), F(29, "width", COORD),
                   F(33, "sub_polygon_index", I16), F(35, "selection_memory_flags", HEX8), F(36, "union_index", U32),
                   F(40, "bool_40", BOOL), F(41, "v7_layer_id", HEX32), F(45, "keepout_restrictions", U32)]
_ARC = COMMON + [F(13, "center_x", COORD), F(17, "center_y", COORD), F(21, "radius", COORD),
                 F(25, "start_angle_degrees", F64()), F(33, "end_angle_degrees", F64()), F(41, "width", COORD),
                 F(45, "sub_polygon_index", I16), F(47, "selection_memory_flags", HEX8), F(48, "union_index", U32),
                 F(52, "v7_layer_id", HEX32), F(56, "keepout_restrictions", U32)]
_FILL = COMMON + [F(13, "x1", COORD), F(17, "y1", COORD), F(21, "x2", COORD), F(25, "y2", COORD),
                  F(29, "rotation_degrees", F64()), F(37, "selection_memory_flags", HEX8), F(38, "union_index", U32),
                  F(42, "v7_layer_id", HEX32), F(46, "keepout_restrictions", U32)]
_V321 = lambda n: n == 321  # noqa: E731
_VIA = COMMON + [
    F(13, "x", COORD), F(17, "y", COORD), F(21, "diameter", COORD), F(25, "hole_size", COORD),
    F(29, "from_layer", LAYER), F(30, "to_layer", LAYER), F(31, "plane_connect_style", CONNECT),
    F(32, "thermal_conductor_width", COORD), F(36, "thermal_spoke_count", U16), F(38, "thermal_air_gap", COORD),
    F(42, "plane_relief_expansion", COORD), F(46, "plane_clearance", COORD), F(50, "paste_mask_expansion", COORD),
    F(54, "solder_mask_expansion", COORD), F(58, "plane_layers_mask", PlaneMask()),
    F(60, "connect_style_cache_state", CACHE), F(61, "conductor_width_cache_state", CACHE),
    F(62, "spoke_count_cache_state", CACHE), F(63, "air_gap_cache_state", CACHE),
    F(64, "relief_expansion_cache_state", CACHE), F(65, "paste_mask_cache_state", CACHE),
    F(66, "solder_mask_cache_state", CACHE), F(67, "plane_clearance_cache_state", CACHE),
    F(68, "plane_layers_cache_state", CACHE), F(69, "selection_memory_flags", HEX8), F(70, "union_index", U32),
    F(74, "diameter_stack_mode", STACK), F(75, "layer_diameters", Array(COORD, 32)),
    F(203, "v7_layer_id", HEX32), F(207, "byte_207", U8), F(208, "byte_208", U8), F(209, "layer_bytes", Array(U8, 32)),
    F(241, "solder_mask_back_enabled", BOOL), F(242, "solder_mask_back_expansion", COORD),
    F(246, "int32_246", I32), F(250, "int32_250", I32), F(254, "int32_254", I32), F(258, "mask_from_hole_edge", BOOL),
    F(259, "identity_guid_a", Guid()), F(275, "identity_guid_b", Guid()),
    F(291, "hole_tolerance_positive", TOL), F(295, "hole_tolerance_negative", TOL), F(299, "byte_299", U8),
    F(300, "polygon_connect_count", I32), F(304, "polygon_connect_entry_size", I32), F(308, "int32_308", I32),
    F(312, "drill_pair", DRILL, _V321), F(320, "trailing_constant", HEX8, _V321),
]
_TEXT = COMMON + [
    F(13, "x", COORD), F(17, "y", COORD), F(21, "height", COORD), F(25, "stroke_font", FONT),
    F(27, "rotation_degrees", F64()), F(35, "mirrored", BOOL), F(36, "stroke_width", COORD), F(40, "is_comment", BOOL),
    F(41, "is_designator", BOOL), F(42, "selection_memory_flags", HEX8), F(43, "use_truetype_fonts", BOOL), F(44, "bold", BOOL),
    F(45, "italic", BOOL), F(46, "font_name", Utf16z(64)), F(110, "inverted", BOOL), F(111, "inverted_border_width", COORD),
    F(115, "wide_strings_index", I32), F(119, "union_index", U32), F(123, "use_inverted_rectangle", BOOL),
    F(124, "inverted_rect_width", COORD), F(128, "inverted_rect_height", COORD), F(132, "justification", JUSTIFY),
    F(133, "inverted_rect_text_offset", COORD), F(137, "barcode_full_width", COORD), F(141, "barcode_full_height", COORD),
    F(145, "barcode_x_margin", COORD), F(149, "barcode_y_margin", COORD), F(153, "barcode_min_width", COORD),
    F(157, "barcode_kind", BARCODE), F(158, "barcode_render_mode", U8),
    F(159, "barcode_inverted", BOOL), F(160, "text_kind", TEXTKIND), F(161, "barcode_font_name", Utf16z(64)),
    F(225, "barcode_show_text", BOOL), F(226, "v7_layer_id", HEX32), F(230, "bool_230", BOOL), F(231, "byte_231", U8),
    F(232, "int32_232", I32), F(236, "int32_236", I32), F(240, "int32_240", I32), F(244, "int32_244", I32),
    F(248, "int32_248", I32),
]
_PADSIZE = [
    F(0, "inner_layer_size_x", Array(COORD, 29)), F(116, "inner_layer_size_y", Array(COORD, 29)),
    F(232, "inner_layer_shape", Array(SHAPE, 29)), F(261, "byte_261", U8), F(262, "hole_type", HOLE), F(263, "hole_slot_length", COORD),
    F(267, "hole_rotation_degrees", F64()), F(275, "layer_offset_x", Array(COORD, 32)),
    F(403, "layer_offset_y", Array(COORD, 32)), F(531, "has_rounded_rectangle", BOOL),
    F(532, "layer_shape", Array(SHAPE, 32)), F(564, "layer_corner_radius_percent", Array(U8, 32)),
    F(628, "tail_entry_count", I32), F(632, "tail_entry_stride", I32), F(636, "stack_entries", PadStackEntries()),
]
_REGION = COMMON + [F(13, "selection_memory_flags", HEX8), F(14, "hole_count", U32),
                    F(18, "parameters", Params()), F(None, "outline", Points()), F(None, "holes", Contours())]
_BODY = COMMON + [F(13, "selection_memory_flags", HEX8), F(14, "hole_count", U32), F(18, "parameters", Params()),
                  F(None, "outline", Points())]
IEEE_SYMBOL = Enum(U8, dict(enumerate([
    "none", "dot", "right-left signal flow", "clock", "active low input", "analog signal in", "not logic connection",
    "shift right", "postponed output", "open collector", "hi-z", "high current", "pulse", "schmitt", "delay", "group line",
    "group bin", "active low output", "pi", "greater or equal", "less or equal", "sigma", "open collector pull-up",
    "open emitter", "open emitter pull-up", "digital signal in", "and", "invertor", "or", "xor", "shift left",
    "input output", "open circuit output", "left-right signal flow", "bidirectional signal flow", "internal pull-up",
    "internal pull-down"])))
STD_LOGIC = Enum(U8, dict(enumerate(["uninitialized", "forcing unknown", "forcing 0", "forcing 1", "hi-z", "weak unknown",
                                     "weak 0", "weak 1", "don't care"])))
_PIN = [
    F(None, "record", U8), F(None, "owner_index", I32), F(None, "owner_part_id", I16), F(None, "owner_part_display_mode", U8),
    F(None, "symbol_inner_edge", IEEE_SYMBOL), F(None, "symbol_outer_edge", IEEE_SYMBOL), F(None, "symbol_inside", IEEE_SYMBOL),
    F(None, "symbol_outside", IEEE_SYMBOL), F(None, "description", Pstr()), F(None, "formal_type", STD_LOGIC),
    F(None, "electrical_type", ELECTRICAL), F(None, "flags", PinFlags()), F(None, "length", I16), F(None, "x", I16),
    F(None, "y", I16), F(None, "color", U32), F(None, "name", Pstr()), F(None, "designator", Pstr()),
    F(None, "swap_id_pin", Pstr()), F(None, "swap_id_part_and_pin", Pstr()), F(None, "default_value", Pstr()),
]

SCHEMAS = {
    "pad.main": Schema(_PAD_MAIN, 52),
    "pad.size": Schema(_PADSIZE, 628),
    "pad.reserved": Schema([F(0, "reserved", HEX8)], 1),
    "track": Schema(_TRACK, 33),
    "arc": Schema(_ARC, 45),
    "fill": Schema(_FILL, 37),
    "via": Schema(_VIA, 31),
    "text": Schema(_TEXT, 25),
    "region": Schema(_REGION, 22),
    "body": Schema(_BODY, 22),
    "schpin": Schema(_PIN, 12),
}

SCH_RECORDS = {1: "Component", 2: "Pin", 3: "IEEE Symbol", 4: "Label", 5: "Bezier", 6: "Polyline", 7: "Polygon", 8: "Ellipse",
               9: "Pie Chart", 10: "Round Rectangle", 11: "Elliptical Arc", 12: "Arc", 13: "Line", 14: "Rectangle",
               15: "Sheet Symbol", 16: "Sheet Entry", 17: "Power Port", 18: "Port", 22: "No ERC", 23: "Error Marker",
               25: "Net Label", 26: "Bus", 27: "Wire", 28: "Text Frame", 29: "Junction", 30: "Image", 31: "Sheet",
               32: "Sheet Name", 33: "Sheet File Name", 34: "Designator", 37: "Bus Entry", 39: "Template", 40: "Task Holder",
               41: "Parameter", 43: "Parameter Set", 44: "Implementation List", 45: "Implementation (model)",
               46: "Map Definer List", 47: "Map Definer", 48: "Implementation Parameters", 200: "Schematic Library",
               209: "Note", 210: "Probe", 211: "Compile Mask", 215: "Harness Connector", 216: "Harness Entry",
               217: "Harness Connector Type", 218: "Signal Harness", 220: "High Level Code Symbol",
               221: "High Level Code Entry", 222: "High Level Code Name", 223: "High Level Code File Name",
               225: "Blanket", 226: "Hyperlink", 240: "Rich Text Document", 241: "RTF Link"}

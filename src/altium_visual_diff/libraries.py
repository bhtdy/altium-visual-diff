"""Altium libraries (.SchLib / .PcbLib): which footprints/symbols changed, how to draw them and a text form for `git diff`.

A library is one OLE file holding many independent components (one top level storage each). A diff of the whole file is
useless, so the changes are found per component from the raw streams (this never fails, whatever the library contains), and
each changed component is rendered on its own with altium-monkey when it can parse the file. Libraries it cannot parse
still get a component list and a line based text diff from the lossless text form.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from functools import lru_cache
from pathlib import Path

from . import libtext
from .altium import Rendered, _entry, _fmt
from .libtext import cfb

PCBLIB = "pcblib"
SCHLIB = "schlib"
_KINDS = {".pcblib": PCBLIB, ".schlib": SCHLIB}
MAX_PARTS = 300  # components reported per library and diff (a freshly added library lists every component)
HEADER = "(library header)"
_EMPTY_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" width="100" height="100"></svg>'


class PartName(str):
    """A library file name that also says which footprint/symbol an entry of the report is about."""

    part: str

    def __new__(cls, name: str, part: str):
        obj = super().__new__(cls, name)
        obj.part = part
        return obj


def lib_kind(path: str | os.PathLike) -> str | None:
    return _KINDS.get(Path(path).suffix.lower())


# --------------------------------------------------------------------------- change detection


_IDS: dict[int, tuple[bytes, str]] = {}
_FAILED: dict[str, Exception] = {}


def _cid(buf: bytes) -> str:
    """sha1 of a library, remembered per buffer: hashing tens of megabytes for every component would dominate the run."""
    hit = _IDS.get(id(buf))
    if hit is not None and hit[0] is buf:
        return hit[1]
    if len(_IDS) > 8:
        _IDS.clear()
    cid = hashlib.sha1(buf).hexdigest()
    _IDS[id(buf)] = (buf, cid)
    return cid


def _digest_streams(node: cfb.Node, h) -> None:
    for child in node.children:
        if child.data is not None:
            h.update(child.path.encode("utf-8", "surrogatepass") + b"\0" + len(child.data).to_bytes(8, "little") + child.data)
        _digest_streams(child, h)


@lru_cache(maxsize=4)
def _digests_cached(key: str, buf: bytes) -> dict[str, str]:
    root = cfb.read(buf).root
    result: dict[str, str] = {}
    rest = hashlib.sha1()
    for child in root.children:
        if child.data is not None:
            rest.update(child.path.encode("utf-8", "surrogatepass") + b"\0" + child.data)
            continue
        h = hashlib.sha1()
        _digest_streams(child, h)
        result[child.name] = h.hexdigest()
    result[""] = rest.hexdigest()
    return result


def part_digests(buf: bytes) -> dict[str, str]:
    """{component storage name: digest of its streams}; "" holds the digest of the library level streams."""
    return _digests_cached(_cid(buf), buf)


_LIBRARY_LEVEL = {"library"}  # PcbLib storage with the footprint catalog: not a footprint


def changed_parts(old: bytes | None, new: bytes | None) -> list[tuple[str, str]]:
    """(component, status) for every component that was added, removed or modified, sorted by name."""
    before = part_digests(old) if old else {}
    after = part_digests(new) if new else {}
    changes = []
    header_changed = before.get("") != after.get("")
    for name in sorted(before.keys() | after.keys(), key=str.casefold):
        if name == "":
            continue
        if name.casefold() in _LIBRARY_LEVEL:
            header_changed = header_changed or before.get(name) != after.get(name)
        elif name not in before:
            changes.append((name, "A"))
        elif name not in after:
            changes.append((name, "D"))
        elif before[name] != after[name]:
            changes.append((name, "M"))
    if not changes and header_changed:
        changes.append((HEADER, "M"))
    return changes


# --------------------------------------------------------------------------- text form


def library_text(buf: bytes, name: str) -> str:
    """The whole library as one text document (used by the git textconv driver)."""
    files = libtext.dump_bytes(buf, name)
    parts = []
    for rel in sorted(files, key=lambda r: (r.startswith("_blobs/"), r)):
        if rel == "_layout.txt":  # physical sector layout, noise for a diff
            continue
        parts.append(f"@@@@ {rel}\n" + files[rel].decode("utf-8", "replace").rstrip("\n") + "\n")
    return "".join(parts)


@lru_cache(maxsize=2)
def _text_files(key: str, buf: bytes, name: str) -> dict[str, bytes]:
    return libtext.dump_bytes(buf, name)


def _part_text_lines(buf: bytes, part: str) -> list[str]:
    from .libtext import store

    files = _text_files(_cid(buf), buf, "library")
    rels = [store.ROOT_FILE, store.fname("Library") + ".txt"] if part == HEADER else [store.fname(part) + ".txt"]
    text = "\n".join(files.get(rel, b"").decode("utf-8", "replace") for rel in rels)
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith(";")]


# --------------------------------------------------------------------------- rendering


def _lift_limits() -> None:
    """
    altium-monkey rejects PcbLibs above hard-coded sanity limits (4096 streams, 8192 directory entries, ...), which real
    footprint libraries exceed. These files come from the user's own repository, so the limits are raised 16-fold. (SchLib
    limits are validated against fixed maxima and cannot be raised; those libraries use the text form.)
    """
    import dataclasses
    import functools
    import importlib

    for module_name, class_name in (("altium_monkey.altium_pcblib", "_PcbLibReadLimits"),):
        module = importlib.import_module(module_name)
        cls = getattr(module, class_name, None)
        if cls is None or isinstance(cls, functools.partial):
            continue
        raised = {
            f.name: f.default * 16
            for f in dataclasses.fields(cls)
            if isinstance(f.default, int) and not isinstance(f.default, bool) and "bytes" not in f.name
        }
        setattr(module, class_name, functools.partial(cls, **raised))


def _open_library(kind: str, data: bytes, store, cid: str):
    if cid in _FAILED:
        raise _FAILED[cid]
    doc = store.doc(cid) if store else None
    if doc is not None:
        return doc
    _lift_limits()
    with tempfile.TemporaryDirectory(prefix="altium-visual-diff-") as tmp:
        path = Path(tmp) / ("library.PcbLib" if kind == PCBLIB else "library.SchLib")
        path.write_bytes(data)
        try:
            if kind == PCBLIB:
                from altium_monkey import AltiumPcbLib

                doc = AltiumPcbLib(str(path))
            else:
                from altium_monkey import AltiumSchLib

                doc = AltiumSchLib(str(path))
        except Exception as exc:
            _FAILED[cid] = exc
            raise
    if store:
        store.put_doc(cid, doc)
    return doc


def _find(items, part: str):
    for item in items:
        if part in (getattr(item, "_source_storage_name", None), getattr(item, "_ole_storage_name", None), item.name):
            return item
    return None


def _footprint_snapshot(fp) -> dict:
    pads = {}
    for pad in fp.pads:
        key = str(pad.designator)
        n = 2
        while key in pads:
            key = f"{pad.designator}#{n}"
            n += 1
        pads[key] = _entry(
            f"pad {pad.designator}",
            shape=pad.top_shape,
            layer=pad.layer,
            x_mil=pad.x_mils,
            y_mil=pad.y_mils,
            width_mil=pad.width_mils,
            height_mil=getattr(pad, "top_height", ""),
            hole_mil=pad.hole_size_mils,
            rotation=pad.rotation,
        )
    counts = {
        name: _entry(name, count=len(getattr(fp, name)))
        for name in ("tracks", "arcs", "fills", "regions", "texts", "vias", "component_bodies")
        if hasattr(fp, name)
    }
    parameters = {k: _entry(k, value=v) for k, v in sorted(dict(fp.parameters or {}).items())}
    return {"pads": pads, "primitives": counts, "parameters": parameters}


def _symbol_snapshot(symbol) -> dict:
    pins = {}
    for pin in symbol.pins:
        key = str(pin.designator)
        n = 2
        while key in pins:
            key = f"{pin.designator}#{n}"
            n += 1
        pins[key] = _entry(
            f"pin {pin.designator} {pin.name}",
            name=pin.name,
            electrical=pin.electrical,
            x_mil=pin.x_mils,
            y_mil=pin.y_mils,
            length_mil=pin.length_mils,
            orientation=pin.orientation_name,
            hidden=pin.is_hidden,
        )
    parameters = {}
    for p in symbol.parameters:
        name = getattr(p, "name", "")
        parameters[name or f"#{len(parameters)}"] = _entry(name, value=getattr(p, "text", ""))
    summary = {"description": _entry("description", value=symbol.description), "parts": _entry("parts", value=symbol.part_count)}
    counts = {
        name: _entry(name, count=len(getattr(symbol, name)))
        for name in ("rectangles", "lines", "arcs", "polylines", "polygons", "labels", "ellipses")
        if hasattr(symbol, name)
    }
    return {"properties": summary, "pins": pins, "parameters": parameters, "graphics": counts}


def _footprint_frame(fp):
    from altium_monkey.altium_pcb_svg_renderer import PcbSvgRenderer

    compute = getattr(PcbSvgRenderer(), "_compute_bounds_mils", None)
    return compute(fp._to_transient_pcbdoc_for_svg()) if compute else None


def _render_footprint(fp, bounds) -> str:
    from dataclasses import replace

    from altium_monkey.altium_pcb_svg_renderer import PcbSvgRenderer, PcbSvgRenderOptions

    options = replace(PcbSvgRenderOptions(), footprint_rule_mask_expansion_zero=True)
    if bounds is None:
        return fp.to_svg()

    class Fixed(PcbSvgRenderer):
        def _compute_bounds_mils(self, pcbdoc):
            return bounds

    return Fixed(options=options).render_board(fp._to_transient_pcbdoc_for_svg())


def _union(bounds):
    found = [b for b in bounds if b]
    if not found:
        return None
    return (min(b[0] for b in found), min(b[1] for b in found), max(b[2] for b in found), max(b[3] for b in found))


def _symbol_canvas(symbols) -> int:
    """Side of the square canvas that holds every symbol around the origin (the renderer places the origin at its centre)."""
    extent = 100
    for s in symbols:
        try:
            extent = max(extent, *(abs(v) for v in s.get_bounds()))
        except Exception:
            pass
    return int(2 * (extent + 60))


_NOISE = ("barcode_font_name",)  # holds stale bytes of Altium's text buffers that change on every save
_NOISE_FIELDS = {"indexinsheet", "ownerindex", "owner_index", "index_in_sheet"}  # positions in the record list, not content
_ID_FIELDS = ("uniqueid", "designator", "name", "libreference", "text", "pattern")
MAX_TEXT_LINES = 6000


def _text_snapshot(buf: bytes | None, part: str) -> dict | None:
    """The stored records of a component as a snapshot: one entry per record (block) with one property per field."""
    if buf is None:
        return None
    snapshot: dict[str, list[dict]] = {}
    stream, current = "", None
    for line in _part_text_lines(buf, part)[:MAX_TEXT_LINES]:
        if any(noise in line for noise in _NOISE):
            continue
        if line.startswith("@@"):
            stream, current = line[2:].strip().strip('"'), None
            continue
        if line.startswith("blk "):
            blocks = snapshot.setdefault(stream, [])
            current = {"header": line.strip(), "props": {}, "n": 0, "slot": len(blocks) + 1}
            blocks.append(current)
            continue
        if current is None:
            continue
        text = line.strip()
        if "=" in text:
            name, value = text.split("=", 1)
            if name.strip().lower() in _NOISE_FIELDS:
                continue
            current["props"][name.strip()] = value.strip()
        else:
            current["n"] += 1
            current["props"][f"#{current['n']}"] = text
    result: dict[str, dict] = {}
    for stream_name, blocks in snapshot.items():
        table: dict[str, dict] = {}
        for block in blocks:
            ident = None
            for field_name in _ID_FIELDS:
                ident = next((v for k, v in block["props"].items() if k.lower() == field_name), None)
                if ident:
                    break
            header = block["header"].split(";")[-1].strip() if ";" in block["header"] else block["header"]
            key = f"{header} {ident}" if ident else f"{header} #{block['slot']}"
            n = 2
            while key in table:
                key = f"{header} {ident or block['slot']} ({n})"
                n += 1
            table[key] = {"label": key, "props": block["props"]}
        result[stream_name] = table
    return result


def with_text_snapshots(pair, old: bytes | None, new: bytes | None, part: str):
    """The same drawings, but the object list is the byte-level text of the component (shows changes nothing draws)."""
    from dataclasses import replace

    result = []
    for rendered, buf in zip(pair, (old, new)):
        if rendered is None or buf is None or part not in part_digests(buf):
            result.append(rendered)
        else:
            result.append(replace(rendered, snapshot=_text_snapshot(buf, part)))
    return tuple(result)


def _text_rendered(kind: str, buf: bytes | None, part: str, note: str) -> Rendered | None:
    if buf is None:
        return None
    snapshot = _text_snapshot(buf, part)
    return Rendered(SCHLIB if kind == SCHLIB else PCBLIB, _EMPTY_SVG, {f"{note}: {name}": table for name, table in snapshot.items()})


def render_part_pair(old: bytes | None, new: bytes | None, name: str, part: str, store=None) -> tuple[Rendered | None, Rendered | None]:
    """Render one footprint/symbol from two revisions of its library in a shared coordinate frame."""
    kind = lib_kind(name)
    if kind is None:
        raise ValueError(f"Not a library: {name}")
    if part == HEADER:
        note = "library header (text)"
        return _text_rendered(kind, old, part, note), _text_rendered(kind, new, part, note)
    old_present = old is not None and part in part_digests(old)
    new_present = new is not None and part in part_digests(new)
    sides = [(old if old_present else None), (new if new_present else None)]
    try:
        docs = []
        libs = []
        for data in sides:
            lib = _open_library(kind, data, store, _cid(data)) if data is not None else None
            item = _find(_collection(kind, lib), part) if lib is not None else None
            if lib is not None and item is None:
                raise LookupError(f"{part} not found by altium-monkey")
            libs.append(lib)
            docs.append(item)
        if kind == PCBLIB:
            bounds = _union(_footprint_frame(fp) for fp in docs if fp is not None)
            return tuple(
                Rendered(PCBLIB, _render_footprint(fp, bounds), _footprint_snapshot(fp)) if fp is not None else None for fp in docs
            )
        canvas = _symbol_canvas([s for s in docs if s is not None])
        return tuple(
            Rendered(SCHLIB, lib.symbol_to_svg(sym.name, auto_fit=False, width=canvas, height=canvas), _symbol_snapshot(sym))
            if sym is not None
            else None
            for lib, sym in zip(libs, docs)
        )
    except Exception as exc:
        note = f"text form (drawing unavailable: {str(exc)[:120]})"
        return _text_rendered(kind, sides[0], part, note), _text_rendered(kind, sides[1], part, note)


def _collection(kind: str, lib):
    return list(lib.footprints if kind == PCBLIB else lib.symbols)

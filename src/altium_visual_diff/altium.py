"""Loading, summarizing and rendering Altium documents (backed by altium-monkey)."""

from __future__ import annotations

import html
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .rendercache import content_id

SCH = "schematic"
PCB = "pcb"
_KINDS = {".schdoc": SCH, ".pcbdoc": PCB, ".schdot": SCH, ".pcbdot": PCB}
# Older Altium versions saved the same OLE format as .Sch/.Pcb, but those extensions are shared with
# other EDA tools, so they are only accepted after the content has been sniffed.
_LEGACY_KINDS = {".sch": SCH, ".pcb": PCB}
OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")


class NotAltiumError(ValueError):
    pass


def kind_for(path: str | os.PathLike) -> str | None:
    return _KINDS.get(Path(path).suffix.lower())


def candidate_kind(path: str | os.PathLike) -> str | None:
    """Kind implied by the file name, including legacy extensions that still need content validation."""
    suffix = Path(path).suffix.lower()
    return _KINDS.get(suffix) or _LEGACY_KINDS.get(suffix)


# A snapshot is {section: {key: {"label": str, "props": {name: str}}}}
Snapshot = dict[str, dict[str, dict]]


@dataclass
class Change:
    section: str
    action: str  # added | removed | changed
    key: str
    label: str
    details: list[str] = field(default_factory=list)


@dataclass
class Rendered:
    kind: str
    svg: str
    snapshot: Snapshot
    text: tuple[str, ...] = ()  # text documents: the lines shown as a unified diff (there is no drawing)


def _entry(label: str, **props) -> dict:
    return {"label": label, "props": {k: _fmt(v) for k, v in props.items()}}


def _fmt(value) -> str:
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return str(value)


def _unique(table: dict, key: str) -> str:
    if key not in table:
        return key
    n = 2
    while f"{key}#{n}" in table:
        n += 1
    return f"{key}#{n}"


def snapshot_schematic(doc) -> Snapshot:
    components: dict[str, dict] = {}
    designators = {}
    for d in doc.designators:
        parent = getattr(d, "parent", None)
        if parent is not None:
            designators[id(parent)] = d.text
    for c in doc.components:
        des = designators.get(id(c), "?")
        params = {p.name: p.text for p in c.parameters if hasattr(p, "name") and hasattr(p, "text")}
        loc = c.location_mils
        props = {
            "designator": des,
            "library reference": c.lib_reference,
            "footprint": c.footprint,
            "description": c.component_description,
            "location": f"({_fmt(loc.x_mils)}, {_fmt(loc.y_mils)}) mil",
            "orientation": c.orientation,
            "mirrored": c.is_mirrored,
        }
        props.update({f"param {k}": v for k, v in sorted(params.items())})
        components[_unique(components, des)] = _entry(f"{des} ({c.lib_reference})", **props)

    def located(items, text_attr):
        table: dict[str, dict] = {}
        for item in items:
            loc = item.location_mils
            text = getattr(item, text_attr, "") or ""
            key = _unique(table, f"{text} @ ({_fmt(loc.x_mils)}, {_fmt(loc.y_mils)})")
            table[key] = _entry(key)
        return table

    wires: dict[str, dict] = {}
    for w in doc.wires:
        pts = " -> ".join(f"({_fmt(p.x_mils)}, {_fmt(p.y_mils)})" for p in w.points_mils)
        key = _unique(wires, pts)
        wires[key] = _entry(key)

    snap: Snapshot = {
        "components": components,
        "net labels": located(doc.net_labels, "text"),
        "power ports": located(doc.power_ports, "text"),
        "ports": located(doc.ports, "name"),
        "wires": wires,
    }
    if doc.sheet_symbols:
        snap["sheet symbols"] = located(doc.sheet_symbols, "file_name")
    return snap


def schematic_components(doc) -> list[dict]:
    """Every component of a schematic with what a bill of materials needs: designator, kind, library reference, footprint, parameters."""
    designators = {}
    for d in doc.designators:
        parent = getattr(d, "parent", None)
        if parent is not None:
            designators[id(parent)] = d.text
    result = []
    for c in doc.components:
        kind = getattr(c, "component_kind", None)
        result.append(
            {
                "designator": designators.get(id(c), "?"),
                "kind": getattr(kind, "name", str(kind)) if kind is not None else "STANDARD",
                "library reference": c.lib_reference or "",
                "footprint": c.footprint or "",
                "description": c.component_description or "",
                "params": {p.name: (p.text or "") for p in c.parameters if hasattr(p, "name") and hasattr(p, "text") and p.name},
            }
        )
    return result


def components_bytes(data: bytes, name: str) -> list[dict]:
    """Parse only: the BOM-relevant components of a schematic document."""
    if _kind_of(data, name) != SCH:
        raise NotAltiumError(f"Not a schematic: {name}")
    with tempfile.TemporaryDirectory(prefix="altium-visual-diff-") as tmp:
        _, doc = _load(_write_temp(tmp, data, SCH, "document"))
        return schematic_components(doc)


def snapshot_pcb(doc) -> Snapshot:
    net_names = [n.name for n in doc.nets]

    def net_of(prim) -> str:
        idx = getattr(prim, "net_index", None)
        if idx is None or not (0 <= idx < len(net_names)):
            return "(no net)"
        return net_names[idx]

    components: dict[str, dict] = {}
    for c in doc.components:
        props = {
            "footprint": c.footprint,
            "layer": c.layer,
            "location": f"({_fmt(c.get_x_mils())}, {_fmt(c.get_y_mils())}) mil",
            "rotation": _fmt(c.get_rotation_degrees()),
            "description": c.description,
        }
        props.update({f"param {k}": v for k, v in sorted(dict(c.parameters or {}).items())})
        components[_unique(components, c.designator or "?")] = _entry(c.designator or "?", **props)

    stats: dict[str, dict] = {}

    def bucket(name: str) -> dict:
        return stats.setdefault(name, {"tracks": 0, "length_mm": 0.0, "vias": 0, "pads": 0, "arcs": 0})

    for t in doc.tracks:
        b = bucket(net_of(t))
        b["tracks"] += 1
        b["length_mm"] += math.hypot(t.end_x - t.start_x, t.end_y - t.start_y) / 10000 * 0.0254
    for v in doc.vias:
        bucket(net_of(v))["vias"] += 1
    for p in doc.pads:
        bucket(net_of(p))["pads"] += 1
    for a in doc.arcs:
        bucket(net_of(a))["arcs"] += 1
    nets = {
        name: _entry(name, **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in s.items()})
        for name, s in sorted(stats.items())
    }
    for name in net_names:
        nets.setdefault(name, _entry(name, tracks=0, length_mm=0, vias=0, pads=0, arcs=0))

    rules: dict[str, dict] = {}
    for r in doc.rules:
        values = getattr(r, "semantic_values", None)
        props = {"kind": getattr(r, "rule_kind", ""), "enabled": getattr(r, "enabled", "")}
        if isinstance(values, dict):
            props.update({str(k): v for k, v in values.items()})
        rules[_unique(rules, r.name or "?")] = _entry(r.name or "?", **props)

    counts = {
        name: _entry(name, count=len(getattr(doc, name)))
        for name in ("tracks", "arcs", "vias", "pads", "fills", "regions", "polygons", "texts", "component_bodies")
        if hasattr(doc, name)
    }
    return {"components": components, "nets": nets, "rules": rules, "primitives": counts}


def _install_speedups() -> None:
    """Memoize two hot, pure helpers of altium-monkey's PCB renderer (they run hundreds of thousands of times per board)."""
    try:
        from altium_monkey.altium_pcb_svg_renderer import PcbSvgRenderer
        from altium_monkey.altium_pcb_layer_ref import PcbLayerRef
    except ImportError:
        return
    if getattr(PcbSvgRenderer, "_altium_visual_diff_patched", False) or hasattr(PcbSvgRenderer, "_render_scope"):
        return  # already patched, or running on the altium-monkey-fast fork which has these optimizations built in

    # The renderer inspects every primitive's to_svg signature for every layer.
    original = PcbSvgRenderer._to_svg_accepts_for_layer
    accepts: dict = {}

    def cached_accepts(to_svg) -> bool:
        key = getattr(to_svg, "__func__", to_svg)
        try:
            return accepts[key]
        except KeyError:
            result = accepts[key] = original(to_svg)
            return result
        except TypeError:  # unhashable callable
            return original(to_svg)

    PcbSvgRenderer._to_svg_accepts_for_layer = staticmethod(cached_accepts)

    # Layer references are frozen value objects, so one instance per layer id is enough.
    for name in ("from_legacy", "from_v7_saved_layer_id"):
        method = getattr(PcbLayerRef, name)
        memo: dict = {}

        def make(method=method, memo=memo):
            def cached(cls, value):
                key = (cls, int(value)) if isinstance(value, (int,)) or hasattr(value, "__int__") else None
                if key is None:
                    return method.__func__(cls, value)
                try:
                    return memo[key]
                except KeyError:
                    result = memo[key] = method.__func__(cls, value)
                    return result

            return classmethod(cached)

        setattr(PcbLayerRef, name, make())

    PcbSvgRenderer._altium_visual_diff_patched = True


def _load(path: str | os.PathLike):
    kind = kind_for(path)
    if kind == SCH:
        from altium_monkey import AltiumSchDoc

        return kind, AltiumSchDoc(str(path))
    if kind == PCB:
        from altium_monkey import AltiumPcbDoc

        _install_speedups()
        return kind, AltiumPcbDoc.from_file(str(path))
    raise ValueError(f"Unsupported Altium file type: {path}")


def _pcb_bounds(doc) -> tuple[float, float, float, float] | None:
    from altium_monkey.altium_pcb_svg_renderer import PcbSvgRenderer

    compute = getattr(PcbSvgRenderer(), "_compute_bounds_mils", None)
    return compute(doc) if compute else None


def _render_pcb_svg(doc, bounds) -> str:
    """Render a PCB; `bounds` pins the coordinate frame (altium-monkey otherwise rebases per file)."""
    if bounds is None:
        return doc.to_svg()
    from altium_monkey.altium_pcb_svg_renderer import PcbSvgRenderer

    class FixedBoundsRenderer(PcbSvgRenderer):
        def _compute_bounds_mils(self, pcbdoc):
            return bounds

    return FixedBoundsRenderer().render_board(doc)


_MECH_PAIR_KEY = re.compile(r"MECHPAIR(\d+)L([12])$", re.IGNORECASE)
_MECH_LAYER_NAME = re.compile(r"MECHANICAL\s*(\d+)$", re.IGNORECASE)
_LAYER_TAG = re.compile(r'<g id="layer-[^"]*"[^>]*>')
_LAYER_TOKEN = re.compile(r'data-layer-token="([^"]*)"')


def _mechanical_pairs(doc) -> dict[str, tuple[int, str]]:
    """Mechanical layers the board declares as component layer pairs: token -> (pair index, 'top' | 'bottom')."""
    raw = getattr(getattr(doc, "board", None), "raw_record", None)
    if not isinstance(raw, dict):
        return {}
    ends: dict[int, dict[str, str]] = {}
    for key, value in raw.items():
        m = _MECH_PAIR_KEY.fullmatch(str(key))
        name = _MECH_LAYER_NAME.fullmatch(str(value or "").strip())
        if m and name:
            ends.setdefault(int(m.group(1)), {})[m.group(2)] = f"MECHANICAL{int(name.group(1))}"
    pairs = {}
    for index, pair in ends.items():
        if len(pair) == 2 and pair["1"] != pair["2"]:
            pairs[pair["1"]] = (index, "top")
            pairs[pair["2"]] = (index, "bottom")
    return pairs


def _annotate_mechanical_pairs(svg: str, pairs: dict[str, tuple[int, str]]) -> str:
    """Tag the layer groups of paired mechanical layers so the viewer can file them under Component Layer Pairs."""
    if not pairs:
        return svg

    def tag(match: re.Match) -> str:
        text = match.group(0)
        token = _LAYER_TOKEN.search(text)
        pair = pairs.get(token.group(1)) if token else None
        if pair is None:
            return text
        return f'{text[:-1]} data-layer-pair="{pair[0]}" data-layer-side="{pair[1]}">'

    return _LAYER_TAG.sub(tag, svg)


_STACK_PREFIX = re.compile(r'(data-layer-(?:display|custom)-name=")Board Layer Stack\s+')


def _tidy_layer_names(svg: str) -> str:
    """Layers of a stack named "Board Layer Stack" come out as "Board Layer Stack Bottom Overlay"; the stack's name says nothing."""
    return _STACK_PREFIX.sub(r"\1", svg)


_SCH_GROUP = re.compile(r'<g id = "([A-Za-z0-9]+)" >')


def _annotate_schematic_components(svg: str, doc) -> str:
    """Tag each component's group with its designator (data-designator), so the viewer can find a component in the drawing.

    The renderer names a group after the component's unique id but says nothing about which component it is."""
    designators = {id(d.parent): d.text for d in doc.designators if getattr(d, "parent", None) is not None}
    names = {}
    for c in doc.components:
        uid, des = getattr(c, "unique_id", None), designators.get(id(c))
        if uid and des:
            names[uid] = des
    if not names:
        return svg
    return _SCH_GROUP.sub(lambda m: f'<g id = "{m.group(1)}" data-designator="{html.escape(names[m.group(1)], quote=True)}" >' if m.group(1) in names else m.group(0), svg)


def _render(kind: str, doc, bounds=None) -> Rendered:
    if kind == SCH:
        return Rendered(kind, _annotate_schematic_components(doc.to_svg(), doc), snapshot_schematic(doc))
    svg = _tidy_layer_names(_annotate_mechanical_pairs(_render_pcb_svg(doc, bounds), _mechanical_pairs(doc)))
    return Rendered(kind, svg, snapshot_pcb(doc))


def render_file(path: str | os.PathLike) -> Rendered:
    """Parse an Altium file and produce its SVG rendering and semantic snapshot."""
    kind, doc = _load(path)
    return _render(kind, doc, _pcb_bounds(doc) if kind == PCB else None)


def sniff_kind(data: bytes) -> str | None:
    """Identify a document from OLE directory entry names when no usable extension exists."""
    if "Board6".encode("utf-16-le") in data:
        return PCB
    if "FileHeader".encode("utf-16-le") in data:
        return SCH
    return None


def _kind_of(data: bytes, name: str) -> str:
    kind = kind_for(name)
    if kind:
        return kind
    sniffed = sniff_kind(data) if data.startswith(OLE_MAGIC) else None
    legacy = _LEGACY_KINDS.get(Path(name).suffix.lower())
    if sniffed is None or (legacy and legacy != sniffed):
        raise NotAltiumError(f"Not a recognized Altium schematic or PCB document: {name}")
    return sniffed


def _write_temp(tmp: str, data: bytes, kind: str, stem: str) -> Path:
    target = Path(tmp) / f"{stem}{'.SchDoc' if kind == SCH else '.PcbDoc'}"
    target.write_bytes(data)
    return target


def render_bytes(data: bytes, name: str) -> Rendered:
    """Render a document from raw bytes (e.g. a Git blob); `name` supplies the extension."""
    kind = _kind_of(data, name)
    with tempfile.TemporaryDirectory(prefix="altium-visual-diff-") as tmp:
        return render_file(_write_temp(tmp, data, kind, "document"))


def snapshot_bytes(data: bytes, name: str) -> Snapshot:
    """Parse only (no SVG rendering); used for fast text diffs."""
    kind = _kind_of(data, name)
    with tempfile.TemporaryDirectory(prefix="altium-visual-diff-") as tmp:
        _, doc = _load(_write_temp(tmp, data, kind, "document"))
        return snapshot_schematic(doc) if kind == SCH else snapshot_pcb(doc)


def _union_bounds(found):
    found = [b for b in found if b]
    if not found:
        return None
    return (min(b[0] for b in found), min(b[1] for b in found), max(b[2] for b in found), max(b[3] for b in found))


def render_pair(old: bytes | None, new: bytes | None, name: str, store=None) -> tuple[Rendered | None, Rendered | None]:
    """
    Render two revisions of a document so their SVGs share one coordinate frame.

    With a ``store`` (see rendercache.RenderStore) each side is looked up by content first, so a document that already appeared
    in an earlier diff is neither parsed nor rendered again.
    """
    from .textdocs import render_pair as render_text_pair, text_kind

    if text_kind(name):
        return render_text_pair(old, new, name)
    kind = _kind_of(new if new is not None else old, name)
    sides = [("old", old), ("new", new)]
    ids = {stem: (content_id(data) if data is not None else None) for stem, data in sides}
    docs: dict[str, object] = {}

    def document(stem: str, data: bytes):
        cid = ids[stem]
        if cid in docs:
            return docs[cid]
        doc = store.doc(cid) if store else None
        if doc is None:
            with tempfile.TemporaryDirectory(prefix="altium-visual-diff-") as tmp:
                doc = _load(_write_temp(tmp, data, kind, stem))[1]
            if store:
                store.put_doc(cid, doc)
        docs[cid] = doc
        return doc

    bounds = None
    if kind == PCB:
        found = []
        for stem, data in sides:
            if data is None:
                continue
            known, value = store.bounds(ids[stem]) if store else (False, None)
            if not known:
                value = _pcb_bounds(document(stem, data))
                if store:
                    store.put_bounds(ids[stem], value)
            found.append(value)
        bounds = _union_bounds(found)

    results = []
    for stem, data in sides:
        if data is None:
            results.append(None)
            continue
        key = store.key(kind, ids[stem], bounds) if store else None
        rendered = store.get(key) if store else None
        if rendered is None:
            rendered = _render(kind, document(stem, data), bounds)
            if store:
                store.put(key, rendered)
        results.append(rendered)
    return results[0], results[1]


def diff_snapshots(old: Snapshot | None, new: Snapshot | None) -> list[Change]:
    old = old or {}
    new = new or {}
    changes: list[Change] = []
    for section in list(dict.fromkeys([*old, *new])):
        o, n = old.get(section, {}), new.get(section, {})
        for key in o.keys() - n.keys():
            changes.append(Change(section, "removed", key, o[key]["label"]))
        for key in n.keys() - o.keys():
            changes.append(Change(section, "added", key, n[key]["label"]))
        for key in o.keys() & n.keys():
            op, np_ = o[key]["props"], n[key]["props"]
            details = [
                f"{name}: {op.get(name, '(none)')} -> {np_.get(name, '(none)')}"
                for name in dict.fromkeys([*op, *np_])
                if op.get(name) != np_.get(name)
            ]
            if details:
                changes.append(Change(section, "changed", key, n[key]["label"], details))
    order = {"removed": 0, "added": 1, "changed": 2}
    changes.sort(key=lambda c: (c.section, order[c.action], c.label))
    return changes


def dump_snapshot(snapshot: Snapshot) -> str:
    """Stable, line-oriented text form used for `git diff` textconv."""
    lines: list[str] = []
    for section, entries in snapshot.items():
        lines.append(f"[{section}] ({len(entries)})")
        for key in sorted(entries):
            entry = entries[key]
            props = "; ".join(f"{k}={v}" for k, v in entry["props"].items())
            lines.append(f"  {entry['label']}" + (f"  |  {props}" if props else ""))
    return "\n".join(lines) + "\n"

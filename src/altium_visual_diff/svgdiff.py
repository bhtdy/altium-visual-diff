"""Element-level diff of two SVG renderings of the same kind of document.

Both renderers emit flat, transform-free groups, so leaf elements can be compared
by their serialized form. The result is a single SVG where every leaf carries a
`gad-same`, `gad-add` or `gad-rem` class that the viewer styles.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

_OPAQUE = {"defs", "style", "clipPath", "mask", "metadata", "title", "desc", "symbol", "linearGradient", "radialGradient", "pattern", "filter"}


@dataclass
class SvgDiffStats:
    same: int = 0
    added: int = 0
    removed: int = 0


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _leaves(root: ET.Element):
    """Yield (leaf, ancestors) for every diffable leaf element."""
    stack = [(root, ())]
    while stack:
        el, anc = stack.pop()
        tag = _local(el.tag)
        if tag in _OPAQUE:
            continue
        children = list(el)
        if not children and el is not root and tag != "g":
            yield el, anc
            continue
        for child in reversed(children):
            stack.append((child, anc + (el,)))


def _image_fingerprint(href: str) -> str:
    """Hash decoded pixels so re-encoded (but identical) embedded images compare equal."""
    try:
        header, payload = href.split(",", 1)
        if ";base64" not in header or not header.startswith("data:image/") or "svg" in header:
            return href
        from PIL import Image

        with Image.open(io.BytesIO(base64.b64decode(payload))) as img:
            rgba = img.convert("RGBA")
            return f"pixels:{rgba.size}:{hashlib.blake2b(rgba.tobytes(), digest_size=12).hexdigest()}"
    except Exception:
        return href


_IGNORED_NAME: dict[str, bool] = {}


def _ignored(name: str) -> bool:
    try:
        return _IGNORED_NAME[name]
    except KeyError:
        result = _IGNORED_NAME[name] = name in ("class", "id") or name.startswith("data-")
        return result


def _key(el: ET.Element) -> str:
    # ids, data-* metadata and indices are renumbered between saves; only geometry/style is visual.
    attrs = sorted(
        (k, _image_fingerprint(v) if k.endswith("href") else v) for k, v in el.attrib.items() if not _ignored(k)
    )
    text = (el.text or "").strip()
    raw = f"{el.tag}|{attrs}|{text}"
    return hashlib.blake2b(raw.encode("utf-8", "replace"), digest_size=12).digest().hex()


_NAMED_LIGHT = {"white", "#fff", "#ffffff"}


def _is_light_fill(color: str | None) -> bool:
    if not color:
        return False
    c = color.strip().lower()
    if c in _NAMED_LIGHT:
        return True
    if len(c) == 7 and c.startswith("#"):
        try:
            r, g, b = (int(c[i : i + 2], 16) for i in (1, 3, 5))
        except ValueError:
            return False
        return 0.299 * r + 0.587 * g + 0.114 * b > 215
    return False


def _add_class(el: ET.Element, cls: str) -> None:
    existing = el.get("class")
    el.set("class", f"{existing} {cls}" if existing else cls)


def _mark_same(el: ET.Element) -> None:
    # Near-white fills (sheet/board backgrounds) must stay light when unchanged content is greyed out.
    _add_class(el, "gad-same gad-light" if _is_light_fill(el.get("fill")) else "gad-same")


def _viewbox(root: ET.Element):
    vb = root.get("viewBox")
    if vb:
        parts = [float(p) for p in re.split(r"[ ,]+", vb.strip())]
        if len(parts) == 4:
            return parts
    return None


_LAYER_START = re.compile(r'<g id="(layer-[^"]*)"')
# Attributes the element comparison ignores (see _key): ids and data-* metadata are renumbered between saves.
_IGNORED_ATTRS = re.compile(r'\s(?:id|data-[\w-]+)="[^"]*"')


def _layer_chunks(svg: str) -> dict[str, str]:
    """Split an SVG into its per-layer text (from one layer group's start tag to the next one's)."""
    starts = [(m.group(1), m.start()) for m in _LAYER_START.finditer(svg)]
    chunks: dict[str, str] = {}
    for i, (layer_id, start) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else len(svg)
        chunks[layer_id] = svg[start:end]
    return chunks


def _identical_layers(old_svg: str, new_svg: str) -> set[str]:
    """Layers whose visual content is the same on both sides (the usual case: a change touches a few layers)."""
    old, new = _layer_chunks(old_svg), _layer_chunks(new_svg)
    # Whatever follows the last layer group (closing tags, overlays) is part of its chunk, so it is only trusted when
    # the two documents agree on the order of layers.
    if list(old) != list(new):
        return set()
    identical = set()
    for layer_id, text in new.items():
        other = old[layer_id]
        if other == text or _IGNORED_ATTRS.sub("", other) == _IGNORED_ATTRS.sub("", text):
            identical.add(layer_id)
    return identical


def _layer_of(ancestors: tuple) -> str | None:
    for parent in reversed(ancestors):
        pid = parent.get("id")
        if pid and pid.startswith("layer-"):
            return pid
    return None


def diff_svg(old_svg: str | None, new_svg: str | None, skip_identical_layers: bool = True) -> tuple[str, SvgDiffStats]:
    """Return (diff svg text, stats). Either side may be None for added/removed files."""
    if old_svg is None and new_svg is None:
        raise ValueError("at least one side is required")
    old_root = ET.fromstring(old_svg) if old_svg else None
    new_root = ET.fromstring(new_svg) if new_svg else None
    base = new_root if new_root is not None else old_root
    stats = SvgDiffStats()

    # Layers that are textually identical need no per-element comparison: every leaf in them is unchanged.
    same_layers = _identical_layers(old_svg, new_svg) if skip_identical_layers and old_root is not None and new_root is not None else set()

    def keyed(root):
        out = []
        for el, anc in _leaves(root):
            out.append((el, anc, None if same_layers and _layer_of(anc) in same_layers else _key(el)))
        return out

    old_leaves = keyed(old_root) if old_root is not None else []
    new_leaves = keyed(new_root) if new_root is not None else []

    old_counts: dict[str, int] = {}
    for _, _, k in old_leaves:
        if k is not None:
            old_counts[k] = old_counts.get(k, 0) + 1
    new_counts: dict[str, int] = {}
    for _, _, k in new_leaves:
        if k is not None:
            new_counts[k] = new_counts.get(k, 0) + 1

    budget = dict(old_counts)
    for el, _, k in new_leaves:
        if k is None or budget.get(k, 0) > 0:
            if k is not None:
                budget[k] -= 1
            _mark_same(el)
            stats.same += 1
        else:
            _add_class(el, "gad-add")
            stats.added += 1

    budget = dict(new_counts)
    removed: list[tuple[ET.Element, tuple]] = []
    for el, anc, k in old_leaves:
        if k is None:
            continue
        if budget.get(k, 0) > 0:
            budget[k] -= 1
        else:
            removed.append((el, anc))
            stats.removed += 1

    ids = {el.get("id"): el for el in base.iter() if el.get("id")}
    fallback = _first_group(base)
    if new_root is None:
        # Deleted file: the old tree is the base and everything in it is removed.
        for el, _, _ in old_leaves:
            _add_class(el, "gad-rem")
    else:
        for el, anc in removed:
            target = fallback
            for parent in reversed(anc):
                pid = parent.get("id")
                if pid and pid in ids and _local(ids[pid].tag) == "g":
                    target = ids[pid]
                    break
                if pid and (pid.startswith("layer-") or parent.get("data-designator")) and _local(parent.tag) == "g":
                    # A layer, or a schematic component, that only the old document has (it was removed): keep it as a group of its own, so the
                    # layer can still be switched on and the component is still known by its designator.
                    target = ET.SubElement(fallback, parent.tag, dict(parent.attrib))
                    ids[pid] = target
                    break
            clone = copy.deepcopy(el)
            _add_class(clone, "gad-rem")
            target.append(clone)

    _merge_viewbox(base, old_root, new_root)
    _drop_metadata(base)
    apply_layer_colors(base)
    _slim(base)
    return ET.tostring(base, encoding="unicode"), stats


_BLACK = {"#000000", "#000", "black"}


def apply_layer_colors(root: ET.Element) -> int:
    """Repaint black fills/strokes with their layer's colour.

    altium-monkey falls back to black for some primitives (e.g. copper regions without a net),
    which hides them against the dark layer colours and contradicts the layer legend.
    """
    fixed = 0
    for group in root.iter():
        color = group.get("data-color") if _local(group.tag) == "g" else None
        if not color or color.strip().lower() in _BLACK:
            continue
        for el in group.iter():
            if el is group:
                continue
            for attr in ("fill", "stroke"):
                if (el.get(attr) or "").strip().lower() in _BLACK:
                    el.set(attr, color)
                    fixed += 1
    return fixed


_KEEP_DATA = {"data-primitive", "data-net", "data-component", "data-pad-designator", "data-polygon"}


def _slim(root: ET.Element) -> None:
    """Drop bulky per-element metadata (layer info lives on the layer groups)."""
    for el in root.iter():
        cls = el.get("class", "")
        if "gad-" not in cls:
            continue
        for name in [k for k in el.attrib if (k.startswith("data-") and k not in _KEEP_DATA) or k == "id"]:
            del el.attrib[name]


def _first_group(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if _local(el.tag) == "g" and el.get("id") == "scene":
            return el
    for el in root:
        if _local(el.tag) == "g":
            return el
    return root


def _merge_viewbox(base: ET.Element, old_root, new_root) -> None:
    boxes = [b for b in (_viewbox(r) for r in (old_root, new_root) if r is not None) if b]
    if len(boxes) < 2:
        return
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    base.set("viewBox", f"{x0:g} {y0:g} {x1 - x0:g} {y1 - y0:g}")


def _drop_metadata(root: ET.Element) -> None:
    for parent in list(root.iter()):
        for child in list(parent):
            if _local(child.tag) == "metadata":
                parent.remove(child)

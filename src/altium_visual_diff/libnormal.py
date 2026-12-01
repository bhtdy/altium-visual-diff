"""Order- and bookkeeping-independent view of the stored records of a library component.

Altium rewrites a whole library when any component changes, and every rewrite shuffles things that mean nothing: records are
stored in a different order, per-save ids (``UniqueID``, ``IndexInSheet``) change, the font table is renumbered (so ``FontID=14``
becomes ``FontID=4`` for the same font) and byte-level type tags carry the position of the record that follows them. Compared
line by line this makes almost every component of a re-saved library look changed. Here a component is reduced to a multiset of
records without those, so only real content differences remain.
"""

from __future__ import annotations

import collections
import hashlib
import re
from dataclasses import dataclass, field

# Written by Altium on every save: positions in the record list, random ids, stale buffers.
NOISE_FIELDS = {
    "indexinsheet", "ownerindex", "owner_index", "index_in_sheet", "uniqueid", "unique_id", "primitiveindex",
    "template_link_guid_a", "template_link_guid_b", "identity_guid_a", "identity_guid_b",  # fresh GUIDs on every save
    "format_marker", "reserved_marker",  # which of Altium's record layouts was written
    "modelid", "model.checksum",  # a re-embedded 3D model gets a new id and checksum without changing
    "currentpartid",  # which part of a multi-part symbol was showing when the library was saved
    "wide_strings_index",  # position in the footprint's string table
}
NOISE_PREFIXES = ("unknown@", "reserved")  # padding and reserved bytes whose length varies between saves
NOISE_LINES = ("barcode_font_name",)
_TYPE_TAG = re.compile(r"^byte [0-9a-fA-F]{2}\b")  # "byte 02  ; #19 Pad on Top Layer "18"": names the record that follows by its position
_FONT_ATTRIBUTES = ("FontName", "Size", "Bold", "Italic", "Underline", "StrikeOut", "Rotation")
_FONT_FIELD = re.compile(r"(^|[._])font_?id$", re.IGNORECASE)
_IDENTITY_FIELDS = ("name", "designator", "libreference", "pattern", "modelname", "designitemid", "text")
_GEOMETRY_FIELDS = ("layer", "x", "y", "center_x", "center_y", "x1", "y1", "location.x", "location.y")
# Library header lines that only restate the component list or the font table.
_HEADER_LISTING = re.compile(
    r"^\s*(libref|compdescr|partcount|sectionkey|compcount|fontidcount|fontname|size|bold|italic|underline|strikeout|rotation"
    r"|componentcount|partcountall)\d*\s*=",
    re.IGNORECASE,
)


@dataclass
class Block:
    stream: str
    header: str
    props: dict[str, str] = field(default_factory=dict)

    @property
    def signature(self) -> tuple:
        return (self.stream, self.header, tuple(sorted(self.props.items())))


def fonts_of(header_lines: list[str]) -> dict[str, str]:
    """{font id: 'Times New Roman 10 bold'} from the font table in a SchLib header."""
    raw: dict[str, dict[str, str]] = collections.defaultdict(dict)
    for line in header_lines:
        match = re.match(r"\s*([A-Za-z]+?)(\d+)\s*=\s*(.*)$", line)
        if match and match.group(1) in _FONT_ATTRIBUTES:
            raw[match.group(2)][match.group(1)] = match.group(3).strip()
    result = {}
    for font_id, attrs in raw.items():
        parts = [attrs.get("FontName", "?"), attrs.get("Size", "?")]
        parts += [name.lower() for name in ("Bold", "Italic", "Underline", "StrikeOut") if attrs.get(name, "").lower() in ("1", "true", "t")]
        if attrs.get("Rotation", "0") not in ("0", ""):
            parts.append("rot " + attrs["Rotation"])
        result[font_id] = " ".join(parts)
    return result


def parse_blocks(lines: list[str], fonts: dict[str, str] | None = None) -> list[Block]:
    blocks: list[Block] = []
    stream, current = "", None
    for line in lines:
        if any(noise in line for noise in NOISE_LINES):
            continue
        if line.startswith("@@"):
            stream, current = line[2:].strip().strip('"'), None
            continue
        if line.startswith("blk "):
            current = Block(stream, line.strip().split(";")[-1].strip() if ";" in line else line.strip())
            blocks.append(current)
            continue
        if current is None:
            continue
        text = line.strip()
        if _TYPE_TAG.match(text):
            continue
        if "=" in text:
            name, value = (part.strip() for part in text.split("=", 1))
            lowered = name.lower()
            if lowered in NOISE_FIELDS or lowered.startswith(NOISE_PREFIXES):
                continue
            if lowered == "font_name":
                value = value.split(" ~ ", 1)[0]  # stale bytes of Altium's text buffer follow the name
            if fonts and _FONT_FIELD.search(name) and value in fonts:
                value = fonts[value]
            current.props[name] = value
        else:
            current.props[f"#{sum(k.startswith('#') for k in current.props) + 1}"] = text
    return _without_default_margins(blocks)


_MARGIN_STREAM = "PinVerticalMarginData"  # newer Altium versions write this stream for every symbol, usually all zero


def _without_default_margins(blocks: list[Block]) -> list[Block]:
    """Drops the pin margin stream of a symbol when every margin in it is zero: its mere presence is a format upgrade, not an edit."""
    in_stream: dict[str, list[Block]] = collections.defaultdict(list)
    for block in blocks:
        if block.stream.split("/")[-1] == _MARGIN_STREAM:
            in_stream[block.stream].append(block)
    drop = {
        id(block)
        for members in in_stream.values()
        if all(b.props.get("PINDESIGNATORVERTICALMARGIN", "0") == "0" for b in members)
        for block in members
    }
    return [block for block in blocks if id(block) not in drop] if drop else blocks


def signature(blocks: list[Block]) -> collections.Counter:
    return collections.Counter(block.signature for block in blocks)


def header_signature(lines: list[str]) -> collections.Counter:
    """The library header without the component list and the font table (those follow from the components)."""
    return collections.Counter(line.strip() for line in lines if not _HEADER_LISTING.match(line) and not _TYPE_TAG.match(line.strip()))


def snapshot(blocks: list[Block]) -> dict[str, dict[str, dict]]:
    """{stream: {label: {"label", "props"}}} with labels that name the record, never its position or random id."""
    result: dict[str, dict[str, dict]] = {}
    for block in sorted(blocks, key=lambda b: (b.stream, b.header, sorted(b.props.items()))):
        lowered = {k.lower(): v for k, v in block.props.items()}
        ident = next((lowered[k] for k in _IDENTITY_FIELDS if lowered.get(k)), None)
        if ident is None:
            geometry = [f"{k}={lowered[k]}" for k in _GEOMETRY_FIELDS if lowered.get(k)]
            ident = "@ " + " ".join(geometry) if geometry else None
        if ident is None:
            digest = hashlib.sha1(repr(sorted(block.props.items())).encode()).hexdigest()[:6]
            ident = f"({digest})"
        table = result.setdefault(block.stream, {})
        base = f"{block.header} {ident}"
        key, n = base, 2
        while key in table:
            key = f"{base} ({n})"
            n += 1
        table[key] = {"label": key, "props": block.props}
    return result

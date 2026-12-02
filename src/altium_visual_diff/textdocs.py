"""Text-based Altium documents: project files, output jobs, BOMs, library packages, ...

Their content is plain text, so a line diff would work, but the files are written in an order and with numbering that make
line diffs noisy (``[Document7]`` becomes ``[Document8]`` when a sheet is inserted). Each file is parsed into the same
snapshot structure the schematic and PCB diffs use: entities with an identity that survives renumbering, and properties.
"""

from __future__ import annotations

import csv
import difflib
import io
import re
from pathlib import Path

from .altium import NotAltiumError, Rendered

INI = "ini"
RECORDS = "records"

# extension -> (kind, format)
_EXTENSIONS = {
    ".prjpcb": ("project", INI),
    ".prjscr": ("project", INI),
    ".prjfpg": ("project", INI),
    ".prjemb": ("project", INI),
    ".libpkg": ("library package", INI),
    ".dsnwrk": ("workspace", INI),
    ".outjob": ("output job", INI),
    ".bomdoc": ("bom", RECORDS),
    ".prjpcbstructure": ("project structure", RECORDS),
}
KINDS = {kind for kind, _ in _EXTENSIONS.values()}
MAX_TEXT_LINES = 20000

_FRIENDLY = {
    "Document": "Documents",
    "Parameter": "Parameters",
    "ProjectVariant": "Variants",
    "Configuration": "Configurations",
    "OutputGroup": "Output groups",
    "GeneratedDocument": "Generated documents",
}
_ID_KEYS = ("DocumentPath", "Name", "Description", "FileName", "Path", "DocumentName")
_BOM_NOISE = {"FILENAME", "DATE", "TIME"}  # rewritten on every save of the BOM
_PART_CHOICE_NOISE = {"AVAILABLEQUANTITY", "LASTUPDATEDAT", "LASTUPDATED", "PRICECOUNT"}  # supplier data refreshed whenever the BOM is opened online


def text_kind(path: str | Path) -> str | None:
    entry = _EXTENSIONS.get(Path(path).suffix.lower())
    return entry[0] if entry else None


def decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").replace("\r\n", "\n").replace("\r", "\n")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _sniffed(data: bytes, name: str) -> tuple[str, str, str]:
    """(kind, format, text) of a document, or NotAltiumError when its content is not what the extension promises."""
    kind, fmt = _EXTENSIONS[Path(name).suffix.lower()]
    text = decode(data)
    head = text.lstrip()
    if fmt == INI and not head.startswith("["):
        raise NotAltiumError(f"Not a recognized Altium {kind} file: {name}")
    if fmt == RECORDS and not re.match(r"\|?record=", head, re.IGNORECASE):
        raise NotAltiumError(f"Not a recognized Altium {kind} file: {name}")
    return kind, fmt, text


class _Table:
    def __init__(self) -> None:
        self.groups: dict[str, dict[str, dict]] = {}

    def add(self, group: str, key: str, props: dict[str, str]) -> None:
        table = self.groups.setdefault(group, {})
        base, n = key, 2
        while key in table:
            key = f"{base} ({n})"
            n += 1
        table[key] = {"label": key, "props": props}


# --------------------------------------------------------------------------- INI

def _parse_ini(text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    current: list[tuple[str, str]] | None = None
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current = []
            sections.append((stripped[1:-1], current))
        elif current is not None:
            if "=" in stripped:
                key, value = stripped.split("=", 1)
                current.append((key.strip(), value.strip()))
            elif current:
                current[-1] = (current[-1][0], current[-1][1] + "\n" + stripped)
    return sections


def _expand(key: str, value: str, into: dict[str, str]) -> None:
    """A value that is itself a record (``Record=PageOptions|PrintScale=0.68|...``) becomes one property per field."""
    if value.startswith("Record=") and "|" in value:
        parts = value.split("|")
        into[f"{key}"] = parts[0][len("Record="):]
        for part in parts[1:]:
            name, _, field = part.partition("=")
            into[f"{key}.{name}"] = field
    else:
        into[key] = value


def _props(items: list[tuple[str, str]]) -> dict[str, str]:
    props: dict[str, str] = {}
    for key, value in items:
        _expand(key, value, props)
    return props


def _group_name(base: str) -> str:
    if base in _FRIENDLY:
        return _FRIENDLY[base]
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base).strip()
    return words[:1].upper() + words[1:] + "s"


_SUFFIX = re.compile(r"^(.+?)(\d+)$")


def _by_suffix_index(items: list[tuple[str, str]]) -> dict[int, dict[str, str]] | None:
    """Sections like ``OutputFilePath2=...`` / ``ZoomLevel2=...`` where the trailing number says which item a setting belongs to."""
    matches = [(_SUFFIX.match(k), v) for k, v in items]
    if len(items) < 4 or sum(m is not None for m, _ in matches) < 0.7 * len(items):
        return None
    result: dict[int, dict[str, str]] = {}
    for m, v in matches:
        if m is not None:
            _expand(m.group(1), v, result.setdefault(int(m.group(2)), {}))
    return result if len(result) >= 2 and any(len(p) > 1 for p in result.values()) else None


def _output_group(table: _Table, section: str, items: list[tuple[str, str]]) -> None:
    """An output group lists its outputs and output media as numbered keys; they are told apart by name, not by number."""
    media_names = {int(m.group(1)): v for k, v in items if (m := re.fullmatch(r"OutputMedium(\d+)", k))}
    general: dict[str, str] = {}
    media: dict[int, dict[str, str]] = {}
    outputs: dict[int, dict[str, str]] = {}
    for key, value in items:
        if m := re.fullmatch(r"OutputMedium(\d+)(?:_(.+))?", key):
            _expand(m.group(2) or "Name", value, media.setdefault(int(m.group(1)), {}))
        elif m := re.fullmatch(r"OutputEnabled(\d+)_OutputMedium(\d+)", key):
            medium = media_names.get(int(m.group(2))) or f"medium {m.group(2)}"
            outputs.setdefault(int(m.group(1)), {})[f"Enabled for {medium}"] = value
        elif m := re.fullmatch(r"(OutputType|OutputName|OutputCategory|OutputDocumentPath|OutputVariantName|OutputEnabled|OutputDefault|PageOptions)(\d+)", key):
            _expand(m.group(1), value, outputs.setdefault(int(m.group(2)), {}))
        elif m := re.fullmatch(r"Configuration(\d+)_(.+)", key):
            _expand(f"Configuration {m.group(2)}", value, outputs.setdefault(int(m.group(1)), {}))
        else:
            _expand(key, value, general)

    name = general.get("Name") or section
    table.add("Output groups", name, general)
    for index, props in sorted(media.items()):
        table.add("Output media", f"{name} \u203a {props.get('Name') or f'#{index}'}", props)
    for index, props in sorted(outputs.items()):
        label = props.get("OutputName") or props.get("OutputType") or f"#{index}"
        kind = props.get("OutputType")
        table.add("Outputs", f"{name} \u203a {label}" + (f" ({kind})" if kind and kind != label else ""), props)


def _ini_snapshot(text: str) -> dict:
    table = _Table()
    for section, items in _parse_ini(text):
        numbered = re.fullmatch(r"(.*?[A-Za-z])(\d+)", section)
        if numbered and numbered.group(1) == "OutputGroup":
            _output_group(table, section, items)
        elif numbered:
            props = _props(items)
            identity = next((props[k] for k in _ID_KEYS if props.get(k)), None)
            table.add(_group_name(numbered.group(1)), identity or f"#{numbered.group(2)}", props)
        else:
            indexed = _by_suffix_index(items)
            if indexed is not None:
                for index, props in sorted(indexed.items()):
                    table.add(f"{section} (per item)", f"{section} #{index}", props)
            else:
                table.add("Settings", section, _props(items))
    return table.groups


# --------------------------------------------------------------------------- records

_FIELD = re.compile(r"(?:^|\|)([A-Za-z][A-Za-z0-9_]*)=")


def _parse_records(text: str) -> list[dict[str, str]]:
    """Records start on a line beginning with ``|RECORD=`` (BOM) or ``Record=``; other lines continue the previous value."""
    chunks: list[str] = []
    for line in text.split("\n"):
        if re.match(r"\|?record=", line, re.IGNORECASE) or not chunks:
            chunks.append(line)
        else:
            chunks[-1] += "\n" + line
    records = []
    for chunk in chunks:
        chunk = chunk.rstrip("\n")
        marks = list(_FIELD.finditer(chunk))
        record: dict[str, str] = {}
        for i, mark in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(chunk)
            record[mark.group(1)] = chunk[mark.end():end]
        if record:
            records.append(record)
    return records


def _csv_params(value: str) -> dict[str, str]:
    """``Comment=X,"Library Name=Y",...``: a CSV list of name=value items."""
    params: dict[str, str] = {}
    try:
        items = next(csv.reader(io.StringIO(value)), [])
    except csv.Error:
        return {}
    for item in items:
        name, sep, val = item.partition("=")
        if sep:
            params[name.strip()] = val
    return params


def _column_list(value: str) -> dict[str, str] | None:
    """``Line #=54!Comment=52!...``: the visible columns of a BOM with their widths, in order."""
    parts = [p for p in value.split("!") if p]
    if len(parts) < 2 or not all("=" in p for p in parts):
        return None
    columns = {"column order": ", ".join(p.rsplit("=", 1)[0] for p in parts)}
    for p in parts:
        name, width = p.rsplit("=", 1)
        columns[f"column {name}"] = width
    return columns


def _bom_snapshot(records: list[dict[str, str]]) -> dict:
    table = _Table()
    owner: dict[str, str] | None = None
    owner_key = ""
    owner_props: dict[str, str] = {}

    def flush() -> None:
        if owner is not None:
            table.add("Components", owner_key, owner_props)

    for record in records:
        kind = record.get("RECORD", "")
        fields = {k: v for k, v in record.items() if k != "RECORD"}
        if kind == "CatalogItem":
            flush()
            owner = record
            owner_key = fields.get("UNIQUEID") or fields.get("DESIGNITEMID") or f"#{len(table.groups.get('Components', {})) + 1}"
            owner_props = {}
            for k, v in fields.items():
                if k == "SELECTEDPARAMETERSHASH" or k == "UNIQUEID":
                    continue
                if k in ("COMPONENTPARAMETERS", "CUSTOMPARAMETERS"):
                    for name, val in _csv_params(v).items():
                        owner_props[f"parameter {name}"] = val
                else:
                    owner_props[k] = v
        elif kind == "PartChoice":
            who = fields.get("SUPPLIER") or fields.get("SUPPLIERSOURCE") or fields.get("PARTCHOICETYPE") or "?"
            number = fields.get("SUPPLIERPARTNO") or fields.get("MANUFACTURERPARTNO") or fields.get("CIIVAID") or "?"
            table.add("Part choices", f"{owner_key or '(no component)'} \u203a {who} {number}", {k: v for k, v in fields.items() if k not in _PART_CHOICE_NOISE})
        elif kind == "PartChoiceGroups" and owner is not None:
            for k, v in fields.items():
                owner_props[f"part choice groups {k.lower()}"] = v
        else:
            props: dict[str, str] = {}
            for k, v in fields.items():
                if kind == "BOM" and k in _BOM_NOISE:
                    continue
                columns = _column_list(v)
                if columns:
                    props.update({f"{k} {n}": x for n, x in columns.items()})
                else:
                    props[k] = v
            table.add("BOM settings", kind or "(unnamed)", props)
    flush()
    return table.groups


def _records_snapshot(records: list[dict[str, str]]) -> dict:
    """Any other record file (one record per line, e.g. the project structure): grouped by record type, identified by file name."""
    table = _Table()
    for i, record in enumerate(records, 1):
        kind = next(iter(record.values()), "record")
        fields = dict(list(record.items())[1:])
        parts = [fields.get(k) for k in ("SourceDocument", "FileName", "Name") if fields.get(k)]
        table.add(kind, " \u203a ".join(parts) if parts else f"#{i}", fields)
    return table.groups


# --------------------------------------------------------------------------- public

def snapshot_text(data: bytes, name: str) -> dict:
    kind, fmt, text = _sniffed(data, name)
    if fmt == INI:
        return _ini_snapshot(text)
    records = _parse_records(text)
    if kind == "bom":
        return _bom_snapshot(records)
    return _records_snapshot(records)


def normalized_text(data: bytes, name: str) -> list[str]:
    """The file as lines for a unified diff; BOM records are split into one field per line."""
    kind, fmt, text = _sniffed(data, name)
    if fmt == INI:
        lines = [line.rstrip() for line in text.split("\n")]
    else:
        lines = []
        for record in _parse_records(text):
            head = next(iter(record.items()), ("RECORD", ""))
            lines.append(f"[{head[1]}]")
            for k, v in list(record.items())[1:]:
                lines.append(f"  {k}={v}".replace("\n", "\n    "))
        lines = "\n".join(lines).split("\n")
    return lines[:MAX_TEXT_LINES]


def render_pair(old: bytes | None, new: bytes | None, name: str) -> tuple[Rendered | None, Rendered | None]:
    kind = text_kind(name)
    sides = []
    for data in (old, new):
        if data is None:
            sides.append(None)
            continue
        sides.append(Rendered(kind, "", snapshot_text(data, name), tuple(normalized_text(data, name))))
    return sides[0], sides[1]


def unified_diff(old: tuple[str, ...], new: tuple[str, ...], context: int = 3) -> list[tuple[str, str]]:
    """(marker, text) lines; marker is ' ', '+', '-' or '@' for a hunk header."""
    out: list[tuple[str, str]] = []
    for line in difflib.unified_diff(old, new, lineterm="", n=context):
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            out.append(("@", line))
        else:
            out.append((line[:1], line[1:]))
    return out

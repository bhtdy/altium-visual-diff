"""Bill of materials comparison of a project: the components its schematics make up at two revisions, shown as a redline table.

The table has a row per component, keyed by designator, with the item number, name, description, manufacturer and manufacturer part
number Altium's Check BOM lists. The manufacturer comes from the part choices of the project's BOM document (.BomDoc), found by the
supplier part number the sheet names, because the sheets only store suppliers. What is not modelled: variants (fitted / not fitted),
channel designator expansion of repeated sheets, and what Altium looks up online when it opens the BOM (lifecycle, prices and stock).
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .altium import Change, components_bytes
from .gitutil import GitError, git, resolve_lfs
from .textdocs import _parse_ini, _parse_records, decode

# A graphical symbol or a "no BOM" part is not on the bill; mechanical parts are (a battery, an SD card).
EXCLUDED_KINDS = {"GRAPHICAL", "STANDARD_NO_BOM", "NET_TIE_NO_BOM"}

COLUMNS = (
    ("designator", "Designator"),
    ("quantity", "Qty"),
    ("item", "Item Number"),
    ("name", "Name"),
    ("description", "Description"),
    ("manufacturer", "Manufacturer"),
    ("mpn", "Manufacturer Part Number"),
)
_TEXT_FIELDS = [key for key, _ in COLUMNS if key not in ("designator", "quantity")]

# A cell is a list of (text, kind) segments; kind is "" (unchanged), "old" (struck through, red), "new" (red) or "arrow".
Segments = list[tuple[str, str]]


# --------------------------------------------------------------------------- reading one side


class Side:
    """The files of a working copy at one revision (``rev`` None = the working tree)."""

    def __init__(self, vcs: str, root: Path, rev: str | None):
        self.vcs, self.root, self.rev = vcs, Path(root), rev

    @property
    def label(self) -> str:
        return self.rev or "working tree"

    def read(self, rel: str) -> bytes | None:
        if self.rev is None:
            path = self.root / rel
            return resolve_lfs(path.read_bytes(), cwd=self.root) if path.is_file() else None
        if self.vcs == "svn":
            from . import svnutil

            try:
                return svnutil.svn("cat", "-r", self.rev, f"{rel}@{self.rev}" if self.rev.isdigit() else rel, cwd=self.root)
            except Exception:
                return None
        proc = subprocess.run(["git", "cat-file", "blob", f"{self.rev}:{rel}"], cwd=self.root, capture_output=True)
        return resolve_lfs(proc.stdout, cwd=self.root) if proc.returncode == 0 else None

    def project_files(self, prefix: str) -> list[str]:
        """Altium project files below ``prefix`` (a folder relative to the root, "" or "." for everything)."""
        prefix = "" if prefix in ("", ".") else prefix.strip("/")
        names: list[str] = []
        if self.rev is None:
            base = self.root / prefix if prefix else self.root
            for dirpath, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d not in (".git", ".svn")]
                names += [posixpath.join(Path(dirpath).relative_to(self.root).as_posix(), f).lstrip("./") for f in files]
        elif self.vcs == "svn":
            from . import svnutil

            try:
                out = svnutil.svn("list", "-R", "-r", self.rev, prefix or ".", cwd=self.root).decode("utf-8", "replace")
            except Exception:
                out = ""
            names = [posixpath.join(prefix, line.strip()) if prefix else line.strip() for line in out.splitlines() if line.strip()]
        else:
            args = ["ls-tree", "-r", "--name-only", "-z", self.rev] + (["--", prefix] if prefix else [])
            names = [n for n in git(*args, cwd=self.root, check=False).decode("utf-8", "replace").split("\0") if n]
        return sorted(n for n in names if n.lower().endswith(".prjpcb"))


def documents_of(project: bytes, project_rel: str, suffix: str | tuple[str, ...]) -> tuple[list[str], list[str]]:
    """(documents of a project file that end in ``suffix``, as paths relative to the root; document paths that leave the working copy)."""
    found, outside = [], []
    folder = posixpath.dirname(project_rel)
    for section, items in _parse_ini(decode(project)):
        if not section.startswith("Document"):
            continue
        for key, value in items:
            if key == "DocumentPath" and value.lower().endswith(suffix):
                rel = posixpath.normpath(posixpath.join(folder, value.replace("\\", "/")))
                (outside if rel.startswith("..") or posixpath.isabs(rel) else found).append(rel)
    return list(dict.fromkeys(found)), outside


def sheets_of(project: bytes, project_rel: str) -> tuple[list[str], list[str]]:
    return documents_of(project, project_rel, (".schdoc", ".sch"))   # .Sch is the extension older projects still use


@dataclass
class Inputs:
    project: bytes | None
    sheets: dict[str, bytes | None] = field(default_factory=dict)
    outside: list[str] = field(default_factory=list)
    boms: dict[str, bytes | None] = field(default_factory=dict)   # the project's BOM documents (.BomDoc): the part choices

    @property
    def digest(self) -> str:
        h = hashlib.sha1()
        for name, data in [("", self.project), *sorted(self.sheets.items()), *sorted(self.boms.items())]:
            h.update(name.encode() + b"\0" + (hashlib.sha1(data).digest() if data is not None else b"-"))
        return h.hexdigest()


def gather(side: Side, project_rel: str) -> Inputs:
    project = side.read(project_rel)
    if project is None:
        return Inputs(None)
    sheets, outside = sheets_of(project, project_rel)
    boms, _ = documents_of(project, project_rel, ".bomdoc")
    return Inputs(project, {rel: side.read(rel) for rel in sheets}, outside, {rel: side.read(rel) for rel in boms})


# --------------------------------------------------------------------------- the BOM


@dataclass
class Bom:
    components: dict[str, dict] = field(default_factory=dict)   # designator -> column values
    sheets: int = 0
    missing: list[str] = field(default_factory=list)            # sheets the project lists that could not be read
    skipped: int = 0                                           # components that are not part of a BOM

    @property
    def parts(self) -> int:
        return len(self.components)


_PARSED: dict[str, list[dict]] = {}


def _parse(data: bytes, name: str) -> list[dict]:
    key = hashlib.sha1(data).hexdigest()
    if key not in _PARSED:
        if len(_PARSED) > 64:
            _PARSED.clear()
        _PARSED[key] = components_bytes(data, name)
    return _PARSED[key]


def natural(text: str) -> list:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


_EXPRESSION_PART = re.compile(r"'[^']*'|\"[^\"]*\"|\+|[^+'\"]+")


def resolve(value: str, *scopes: dict[str, str]) -> str:
    """Altium shows ``=Name`` and ``=ProjNum+'-01-'+ProjRev`` as the parameters they name (component first, then project)."""
    if not value.startswith("="):
        return value
    lookup = {}
    for scope in reversed(scopes):
        lookup.update({k.strip().lower(): v for k, v in scope.items() if v.strip()})
    parts = []
    for token in _EXPRESSION_PART.findall(value[1:]):
        if token == "+":
            continue
        if token[0] in "'\"":
            parts.append(token[1:-1])
        elif token.strip().lower() in lookup:
            parts.append(lookup[token.strip().lower()])
        else:
            return value
    return "".join(parts)


def project_parameters(project: bytes | None) -> dict[str, str]:
    if project is None:
        return {}
    found: dict[str, str] = {}
    for section, items in _parse_ini(decode(project)):
        if section.startswith("Parameter"):
            values = dict(items)
            if values.get("Name"):
                found[values["Name"]] = values.get("Value", "")
    return found


def part_choices(boms: dict[str, bytes | None]) -> dict[str, list[dict[str, str]]]:
    """The part choices of the BOM documents by the library reference (design item) they belong to."""
    choices: dict[str, list[dict[str, str]]] = {}
    for rel in sorted(boms):
        if boms[rel] is None:
            continue
        owner = ""
        for record in _parse_records(decode(boms[rel])):
            kind = record.get("RECORD", "")
            if kind == "CatalogItem":
                owner = record.get("DESIGNITEMID", "")
            elif kind == "PartChoice" and owner:
                choices.setdefault(owner, []).append(record)
    return choices


def _first(params: dict[str, str], *names: str) -> str:
    folded = {k.strip().lower(): v for k, v in params.items() if v.strip()}
    return next((folded[n.lower()] for n in names if n.lower() in folded), "")


def _most_common_part(options: list[dict[str, str]]) -> dict[str, str] | None:
    """The manufacturer part most of the choices name (the first of equally common ones)."""
    counts: dict[tuple[str, str], int] = {}
    for o in options:
        key = (o.get("MANUFACTURER", ""), o.get("MANUFACTURERPARTNO", ""))
        if key[1]:
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return None
    manufacturer, mpn = max(counts, key=lambda k: counts[k])
    return {"MANUFACTURER": manufacturer, "MANUFACTURERPARTNO": mpn}


def sourcing(
    libref: str,
    params: dict[str, str],
    choices: dict[str, list[dict[str, str]]],
    other: dict[str, list[dict[str, str]]] | None = None,
) -> dict[str, str]:
    """Manufacturer, manufacturer part number, supplier and supplier part number of a component: what the sheet names, completed from
    the part choices of the project's BOM document (.BomDoc), where Altium keeps them. In order of preference: the choice with the same
    supplier part number, the same in the BOM document of the other side of the comparison (a committed BomDoc that was not refreshed after
    a part was added knows nothing about it), the manufacturer part most of the choices name, and the same from the other side."""
    supplier, spn = _first(params, "Supplier 1"), _first(params, "Supplier Part Number 1")
    manufacturer = _first(params, "Manufacturer 1", "Manufacturer")
    mpn = _first(params, "Manufacturer Part Number 1", "Manufacturer Part Number", "MPN")
    own = choices.get(libref, [])
    theirs = (other or {}).get(libref, [])
    by_spn = lambda options: next((o for o in options if spn and o.get("SUPPLIERPARTNO", "").lower() == spn.lower()), None)
    pick = by_spn(own) or by_spn(theirs)
    if pick is None and not spn:
        pick = (own or theirs or [None])[0]
    if pick is None:
        pick = _most_common_part(own) or _most_common_part(theirs)
    if pick is not None:
        manufacturer = manufacturer or pick.get("MANUFACTURER", "")
        mpn = mpn or pick.get("MANUFACTURERPARTNO", "")
        supplier = pick.get("SUPPLIER") or supplier
        spn = spn or pick.get("SUPPLIERPARTNO", "")
    return {"manufacturer": manufacturer, "mpn": mpn, "supplier": supplier, "spn": spn}


def build_bom(inputs: Inputs, other: Inputs | None = None) -> Bom:
    """The BOM of one side; ``other`` is the other side of the comparison, whose BOM document can supply what this one lacks."""
    bom = Bom(sheets=sum(1 for d in inputs.sheets.values() if d is not None))
    bom.missing = [rel for rel, data in inputs.sheets.items() if data is None] + inputs.outside
    project = project_parameters(inputs.project)
    choices = part_choices(inputs.boms)
    other_choices = part_choices(other.boms) if other is not None else None
    for rel, data in inputs.sheets.items():
        if data is None:
            continue
        for c in _parse(data, rel):
            if c["kind"] in EXCLUDED_KINDS:
                bom.skipped += 1
                continue
            params = {k: v for k, v in c["params"].items() if v.strip()}
            made = sourcing(c["library reference"], params, choices, other_choices)
            values = {
                "item": resolve(params.get("Item Number", ""), params, project),
                "name": resolve(params.get("Comment") or c["library reference"], params, project),
                "description": resolve(c["description"] or params.get("Description", ""), params, project),
                "manufacturer": resolve(made["manufacturer"], params, project),
                "mpn": resolve(made["mpn"], params, project),
            }
            designator = c["designator"]
            base, n = designator, 2
            while designator in bom.components:
                designator = f"{base} ({n})"
                n += 1
            bom.components[designator] = values
    return bom


# --------------------------------------------------------------------------- the redline table


@dataclass
class Row:
    status: str                        # "same", "changed", "added" or "removed"
    cells: dict[str, Segments]
    sort: list = field(default_factory=list)
    label: str = ""
    designators: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)   # what differs, in words (for the index page and the cache)


_COMPANY_SUFFIX = re.compile(r"[\s,.]+(group|inc|corp|corporation|co|company|ltd|llc|gmbh)\b\.?$", re.IGNORECASE)


def _same(key: str, old: str, new: str) -> bool:
    if key == "manufacturer":   # "Yageo" and "Yageo Group" are one manufacturer
        fold = lambda s: _COMPANY_SUFFIX.sub("", s.strip()).casefold()
        return fold(old) == fold(new)
    return old == new


def _scalar(old: str, new: str, same: bool = False) -> Segments:
    if old == new or same:
        return [(new, "")] if new else []
    if not old:
        return [(new, "new")]
    if not new:
        return [(old, "old")]
    return [(old, "old"), (" \u2192 ", "arrow"), (new, "new")]


def _row(designator: str, old: dict | None, new: dict | None) -> Row:
    names = dict(COLUMNS)
    if old is None or new is None:
        kind = "new" if old is None else "old"
        values = new or old
        cells = {"designator": [(designator, kind)], "quantity": [("1", kind)], **{key: ([(values[key], kind)] if values[key] else []) for key in _TEXT_FIELDS}}
        status, details = ("added" if old is None else "removed"), []
    else:
        cells = {"designator": [(designator, "")], "quantity": [("1", "")], **{key: _scalar(old[key], new[key], _same(key, old[key], new[key])) for key in _TEXT_FIELDS}}
        details = [f"{names[key]}: {old[key] or '(none)'} -> {new[key] or '(none)'}" for key in _TEXT_FIELDS if not _same(key, old[key], new[key])]
        status = "changed" if details else "same"
    return Row(status, cells, natural(designator), f"{designator}  {(new or old)['name']}", [designator], details)


def compare(old: Bom | None, new: Bom | None) -> list[Row]:
    """One row per component, by designator; a part that was swapped is one row with the old values struck out before the new ones."""
    old, new = old or Bom(), new or Bom()
    designators = sorted(old.components.keys() | new.components.keys(), key=natural)
    return [_row(d, old.components.get(d), new.components.get(d)) for d in designators]


def _ranges(designators: list[str]) -> list[str]:
    """R1, R2, R3, R5 -> R1-R3, R5 (a run of two or more consecutive numbers with one prefix is a range)."""
    parsed = [(re.fullmatch(r"(.*?)(\d+)", d), d) for d in designators]
    out: list[str] = []
    i = 0
    while i < len(parsed):
        j = i
        match = parsed[i][0]
        while (
            match and j + 1 < len(parsed) and parsed[j + 1][0] and parsed[j + 1][0].group(1) == match.group(1)
            and int(parsed[j + 1][0].group(2)) == int(parsed[j][0].group(2)) + 1
        ):
            j += 1
        out.append(f"{parsed[i][1]}-{parsed[j][1]}" if j > i else parsed[i][1])
        i = j + 1
    return out


def group(rows: list[Row]) -> list[Row]:
    """Components that look the same and changed the same way share one row (designators as ranges, with their quantity)."""
    groups: dict[tuple, list[Row]] = {}
    for row in rows:
        key = (row.status, *(tuple(row.cells[k]) for k in _TEXT_FIELDS))
        groups.setdefault(key, []).append(row)
    merged = []
    for members in groups.values():
        first = members[0]
        designators = sorted((d for r in members for d in r.designators), key=natural)
        kind = {"added": "new", "removed": "old"}.get(first.status, "")
        cells = dict(first.cells, designator=[(", ".join(_ranges(designators)), kind)], quantity=[(str(len(designators)), kind)])
        label = f"{', '.join(_ranges(designators))}  {first.label.split('  ', 1)[-1]}"
        merged.append(Row(first.status, cells, natural(designators[0]), label, designators, first.details))
    return sorted(merged, key=lambda r: r.sort)


def changes_of(rows: list[Row]) -> list[Change]:
    """One change per differing line, for the index page and the cache (the table itself carries the detail)."""
    return [Change("Components", row.status, row.label, row.label, row.details) for row in group(rows) if row.status != "same"]


def summary(old: Bom | None, new: Bom | None) -> str:
    old, new = old or Bom(), new or Bom()
    return f"{old.parts} -> {new.parts} parts"

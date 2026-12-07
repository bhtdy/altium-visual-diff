"""Bill of materials comparison of a project: the BOM that its schematics make up at two revisions, shown as a redline table.

The BOM is built from the schematic sheets a project file lists, read at each side (a revision or the working tree), with the columns
of Altium's Check BOM: item number, name, description, designators, quantity, manufacturer and part number, supplier and part number.
Components are grouped into BOM lines by item number, comment, footprint and description. The manufacturer comes from the part choices
of the project's BOM document (.BomDoc), found by the supplier part number the sheet names, because the sheets only store suppliers.
What is not modelled: variants (fitted / not fitted), channel designator expansion of repeated sheets, and what Altium looks up online
when it opens the BOM (lifecycle, prices and stock are not stored in the project).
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
    ("item", "Item Number"),
    ("name", "Name"),
    ("description", "Description"),
    ("designators", "Designator"),
    ("quantity", "Quantity"),
    ("manufacturer", "Manufacturer"),
    ("mpn", "Manufacturer Part Number"),
    ("supplier", "Supplier"),
    ("spn", "Supplier Part Number"),
)
_TEXT_FIELDS = [key for key, _ in COLUMNS if key not in ("designators", "quantity")]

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
    lines: dict[tuple, dict] = field(default_factory=dict)      # (item, name, footprint, description) -> column values + "designator list"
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


def sourcing(libref: str, params: dict[str, str], choices: dict[str, list[dict[str, str]]]) -> dict[str, str]:
    """Manufacturer, manufacturer part number, supplier and supplier part number of a component: what the sheet names, completed from
    the BOM document's part choice that has the same supplier part number (the first choice when the sheet names no supplier)."""
    supplier, spn = _first(params, "Supplier 1"), _first(params, "Supplier Part Number 1")
    manufacturer = _first(params, "Manufacturer 1", "Manufacturer")
    mpn = _first(params, "Manufacturer Part Number 1", "Manufacturer Part Number", "MPN")
    options = choices.get(libref, [])
    pick = None
    if spn:
        pick = next((o for o in options if o.get("SUPPLIERPARTNO", "").lower() == spn.lower()), None)
    elif options:
        pick = options[0]
    if pick is None:
        # the supplier part number is not among the choices (a supplier the BOM document did not list): the manufacturer part is still known
        # when every choice names the same one
        parts = {(o.get("MANUFACTURER", ""), o.get("MANUFACTURERPARTNO", "")) for o in options}
        if len(parts) == 1:
            manufacturer, mpn = manufacturer or next(iter(parts))[0], mpn or next(iter(parts))[1]
    else:
        manufacturer = manufacturer or pick.get("MANUFACTURER", "")
        mpn = mpn or pick.get("MANUFACTURERPARTNO", "")
        supplier = pick.get("SUPPLIER") or supplier
        spn = spn or pick.get("SUPPLIERPARTNO", "")
    return {"manufacturer": manufacturer, "mpn": mpn, "supplier": supplier, "spn": spn}


def build_bom(inputs: Inputs) -> Bom:
    bom = Bom(sheets=sum(1 for d in inputs.sheets.values() if d is not None))
    bom.missing = [rel for rel, data in inputs.sheets.items() if data is None] + inputs.outside
    project = project_parameters(inputs.project)
    choices = part_choices(inputs.boms)
    for rel, data in inputs.sheets.items():
        if data is None:
            continue
        for c in _parse(data, rel):
            if c["kind"] in EXCLUDED_KINDS:
                bom.skipped += 1
                continue
            params = {k: v for k, v in c["params"].items() if v.strip()}
            values = {
                "item": resolve(params.get("Item Number", ""), params, project),
                "name": resolve(params.get("Comment") or c["library reference"], params, project),
                "description": resolve(c["description"] or params.get("Description", ""), params, project),
                "footprint": c["footprint"],
                **{k: resolve(v, params, project) for k, v in sourcing(c["library reference"], params, choices).items()},
            }
            designator = c["designator"]
            base, n = designator, 2
            while designator in bom.components:
                designator = f"{base} ({n})"
                n += 1
            bom.components[designator] = values

    groups: dict[tuple, list[str]] = {}
    for designator, values in bom.components.items():
        groups.setdefault((values["item"], values["name"], values["footprint"], values["description"]), []).append(designator)
    for key, designators in groups.items():
        members = sorted(designators, key=natural)
        line = {"designators": members, "quantity": str(len(members))}
        for name in _TEXT_FIELDS:
            distinct = sorted({bom.components[d][name] for d in members if bom.components[d][name]}, key=natural)
            line[name] = ", ".join(distinct)
        bom.lines[key] = line
    return bom


# --------------------------------------------------------------------------- the redline table


@dataclass
class Row:
    status: str                        # "same", "changed", "added" or "removed"
    cells: dict[str, Segments]
    sort: list = field(default_factory=list)
    label: str = ""
    details: list[str] = field(default_factory=list)   # what differs, in words (for the index page and the cache)


def _same(key: str, old: str, new: str) -> bool:
    if key == "supplier":   # "Digi-Key" in a sheet and "DigiKey" in the part choices are one supplier
        return re.sub(r"[^a-z0-9]", "", old.lower()) == re.sub(r"[^a-z0-9]", "", new.lower())
    return old == new


def _scalar(old: str, new: str, same: bool | None = None) -> Segments:
    if old == new or same:
        return [(new, "")] if new else []
    if not old:
        return [(new, "new")]
    if not new:
        return [(old, "old")]
    return [(old, "old"), (" \u2192 ", "arrow"), (new, "new")]


def _compress(names: list[tuple[str, str]]) -> Segments:
    """Designators in natural order with their kinds, joined with commas; runs like D1, D2, D3 of one kind become D1-D3."""
    items: list[tuple[str, str]] = []   # (text, kind)
    i = 0
    split = [(re.match(r"^(.*?)(\d+)$", n), kind) for n, kind in names]
    while i < len(names):
        j = i
        match, kind = split[i]
        while (
            match is not None and j + 1 < len(names) and split[j + 1][0] is not None and split[j + 1][1] == kind
            and split[j + 1][0].group(1) == match.group(1) and int(split[j + 1][0].group(2)) == int(split[j][0].group(2)) + 1
        ):
            j += 1
        items.append((f"{names[i][0]}-{names[j][0]}" if j > i else names[i][0], kind))
        i = j + 1
    out: Segments = []
    for index, (text, kind) in enumerate(items):
        if index:   # the comma belongs to a struck run when both neighbours are struck, so the strike line is not broken
            out.append((", ", kind if items[index - 1][1] == kind else ""))
        out.append((text, kind))
    merged: Segments = []
    for text, kind in out:
        if merged and merged[-1][1] == kind:
            merged[-1] = (merged[-1][0] + text, kind)
        else:
            merged.append((text, kind))
    return merged


def _designators(old: list[str], new: list[str], whole: str = "") -> Segments:
    both = set(old) & set(new)
    names = sorted(set(old) | set(new), key=natural)
    return _compress([(n, whole if whole else ("" if n in both else "old" if n in old else "new")) for n in names])


def _row(old: dict | None, new: dict | None) -> Row:
    shown = new or old
    if old is None or new is None:
        kind = "new" if old is None else "old"
        cells = {key: ([(shown[key], kind)] if shown[key] else []) for key in _TEXT_FIELDS}
        cells["quantity"] = [(shown["quantity"], kind)]
        cells["designators"] = _designators([], shown["designators"], kind) if old is None else _designators(shown["designators"], [], kind)
        status = "added" if old is None else "removed"
        details = []
    else:
        cells = {key: _scalar(old[key], new[key], _same(key, old[key], new[key])) for key in _TEXT_FIELDS}
        cells["quantity"] = _scalar(old["quantity"], new["quantity"])
        cells["designators"] = _designators(old["designators"], new["designators"])
        names = dict(COLUMNS)
        details = [f"{names[key]}: {old[key] or '(none)'} -> {new[key] or '(none)'}" for key in (*_TEXT_FIELDS, "quantity") if not _same(key, old[key], new[key])]
        added, removed = sorted(set(new["designators"]) - set(old["designators"]), key=natural), sorted(set(old["designators"]) - set(new["designators"]), key=natural)
        if added:
            details.append("designators added: " + ", ".join(added))
        if removed:
            details.append("designators removed: " + ", ".join(removed))
        status = "changed" if details else "same"
    label = f"{', '.join(shown['designators'])}  {shown['name']}"
    return Row(status, cells, natural(shown["designators"][0]) if shown["designators"] else [], label, details)


def compare(old: Bom | None, new: Bom | None) -> list[Row]:
    """The BOM lines of both sides as rows: the lines are paired by their full key, then by item number, then by name and description."""
    old, new = old or Bom(), new or Bom()
    old_left, new_left = dict(old.lines), dict(new.lines)
    pairs: list[tuple[dict | None, dict | None]] = []

    def pair_by(key_of) -> None:
        index: dict = {}
        for key, line in new_left.items():
            if key_of(key, line):
                index.setdefault(key_of(key, line), []).append(key)
        for key in list(old_left):
            wanted = key_of(key, old_left[key])
            if wanted and index.get(wanted):
                match = index[wanted].pop(0)
                pairs.append((old_left.pop(key), new_left.pop(match)))

    pair_by(lambda key, line: key)
    pair_by(lambda key, line: ("item", key[0]) if key[0] else None)
    pair_by(lambda key, line: ("name", key[1], key[3]))
    pairs += [(line, None) for line in old_left.values()] + [(None, line) for line in new_left.values()]
    return sorted((_row(a, b) for a, b in pairs), key=lambda row: row.sort)


def changes_of(rows: list[Row]) -> list[Change]:
    """One change per differing BOM line, for the index page and the cache (the table itself carries the detail)."""
    return [Change("BOM lines", row.status, row.label, row.label, row.details) for row in rows if row.status != "same"]


def summary(old: Bom | None, new: Bom | None) -> str:
    old, new = old or Bom(), new or Bom()
    return f"{old.parts} -> {new.parts} parts, {len(old.lines)} -> {len(new.lines)} BOM lines"

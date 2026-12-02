"""Bill of materials comparison of a project: the BOM that its schematics make up at two revisions, and what differs.

The BOM is built from the schematic sheets a project file lists, read at each side (a revision or the working tree). Components are
grouped into BOM lines by comment, footprint and description, like Altium's default BOM template does. What is not modelled: variants
(fitted / not fitted), channel designator expansion of repeated sheets, and parameters supplied by databases or vaults after the sheet was
saved; the sheets are compared as they were stored.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .altium import Change, components_bytes, diff_snapshots
from .gitutil import GitError, git, resolve_lfs
from .textdocs import _parse_ini, decode, snapshot_text

EXCLUDED_KINDS = {"MECHANICAL", "GRAPHICAL", "STANDARD_NO_BOM", "NET_TIE_NO_BOM"}
# Parameters that Altium and the supplier plug-ins rewrite on their own; a change there is not a change of the part.
IGNORED_PARAMETERS = {"comment", "description", "footprint", "libraryreference", "designator"}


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


def documents_of(project: bytes, project_rel: str, suffix: str) -> tuple[list[str], list[str]]:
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
    return documents_of(project, project_rel, ".schdoc")


@dataclass
class Inputs:
    project: bytes | None
    sheets: dict[str, bytes | None] = field(default_factory=dict)
    outside: list[str] = field(default_factory=list)
    boms: dict[str, bytes | None] = field(default_factory=dict)   # the project's BOM documents (.BomDoc): supplier choices, part parameters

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
    components: dict[str, dict] = field(default_factory=dict)   # designator -> properties
    lines: dict[str, dict] = field(default_factory=dict)        # line key -> {"label", "props", "designators"}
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


def resolve_comment(comment: str, params: dict[str, str]) -> str:
    """A comment of the form ``=Value`` shows the parameter of that name; the BOM lists the value it shows."""
    if comment.startswith("="):
        wanted = comment[1:].strip().lower()
        for name, value in params.items():
            if name.lower() == wanted and value.strip():
                return value
    return comment


def natural(text: str) -> list:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


def build_bom(inputs: Inputs) -> Bom:
    bom = Bom(sheets=sum(1 for d in inputs.sheets.values() if d is not None))
    bom.missing = [rel for rel, data in inputs.sheets.items() if data is None] + inputs.outside
    for rel, data in inputs.sheets.items():
        if data is None:
            continue
        for c in _parse(data, rel):
            if c["kind"] in EXCLUDED_KINDS:
                bom.skipped += 1
                continue
            params = {k: v for k, v in c["params"].items() if v.strip()}
            comment = resolve_comment(params.get("Comment") or c["library reference"], params)
            props = {
                "comment": comment,
                "library reference": c["library reference"],
                "footprint": c["footprint"],
                "description": c["description"] or params.get("Description", ""),
            }
            props.update({f"param {k}": v for k, v in sorted(params.items()) if k.replace(" ", "").lower() not in IGNORED_PARAMETERS})
            designator = c["designator"]
            base, n = designator, 2
            while designator in bom.components:
                designator = f"{base} ({n})"
                n += 1
            bom.components[designator] = props

    groups: dict[tuple, list[str]] = {}
    for designator, props in bom.components.items():
        groups.setdefault((props["comment"], props["footprint"], props["description"]), []).append(designator)
    for (comment, footprint, description), designators in groups.items():
        members = sorted(designators, key=natural)
        props = {"quantity": str(len(members)), "designators": ", ".join(members)}
        names = {k for d in members for k in bom.components[d] if k.startswith("param ")}
        for name in sorted(names):
            values = {bom.components[d].get(name, "") for d in members}
            props[name] = next(iter(values)) if len(values) == 1 else "(varies: " + " / ".join(sorted(v or "(none)" for v in values)) + ")"
        label = f"{comment or '(no comment)'}" + (f"  [{footprint}]" if footprint else "") + (f"  {description}" if description else "")
        bom.lines[f"{comment}\0{footprint}\0{description}"] = {"label": label, "props": props, "designators": members}
    return bom


def text_of(bom: Bom) -> tuple[str, ...]:
    """One line per BOM line (what a purchaser reads), for the unified diff next to the change list."""
    rows = sorted(bom.lines.values(), key=lambda line: natural(line["label"]))
    return tuple(f"{line['props']['quantity']:>4} x {line['label']}   ::   {line['props']['designators']}" for line in rows)


# --------------------------------------------------------------------------- comparing


def _designator_changes(old: list[str], new: list[str]) -> list[str]:
    added = sorted(set(new) - set(old), key=natural)
    removed = sorted(set(old) - set(new), key=natural)
    out = []
    if added:
        out.append("designators added: " + ", ".join(added))
    if removed:
        out.append("designators removed: " + ", ".join(removed))
    return out


def compare(old: Bom | None, new: Bom | None) -> list[Change]:
    old, new = old or Bom(), new or Bom()
    changes: list[Change] = []

    def properties(a: dict, b: dict) -> list[str]:
        return [
            f"{name.removeprefix('param ')}: {a.get(name, '(none)')} -> {b.get(name, '(none)')}"
            for name in dict.fromkeys([*a, *b])
            if name not in ("quantity", "designators") and a.get(name) != b.get(name)
        ]

    lines: list[Change] = []
    for key in old.lines.keys() | new.lines.keys():
        a, b = old.lines.get(key), new.lines.get(key)
        if a is None:
            lines.append(Change("BOM lines", "added", key, f"{b['props']['quantity']} x {b['label']}", [f"designators: {b['props']['designators']}"]))
        elif b is None:
            lines.append(Change("BOM lines", "removed", key, f"{a['props']['quantity']} x {a['label']}", [f"designators: {a['props']['designators']}"]))
        else:
            details = []
            if a["props"]["quantity"] != b["props"]["quantity"]:
                details.append(f"quantity: {a['props']['quantity']} -> {b['props']['quantity']}")
            details += _designator_changes(a["designators"], b["designators"])
            details += properties(a["props"], b["props"])
            if details:
                lines.append(Change("BOM lines", "changed", key, b["label"], details))
    order = {"removed": 0, "added": 1, "changed": 2}
    changes += sorted(lines, key=lambda c: (order[c.action], c.label.lower()))

    parts: list[Change] = []
    for designator in old.components.keys() | new.components.keys():
        a, b = old.components.get(designator), new.components.get(designator)
        label = f"{designator}  {(b or a)['comment']}"
        if a is None:
            parts.append(Change("Components", "added", designator, label))
        elif b is None:
            parts.append(Change("Components", "removed", designator, label))
        else:
            details = properties(a, b)
            if details:
                parts.append(Change("Components", "changed", designator, label, details))
    changes += sorted(parts, key=lambda c: (order[c.action], natural(c.key)))
    return changes


def bomdoc_changes(old: Inputs | None, new: Inputs | None) -> list[Change]:
    """Changes of the project's BOM documents: the supplier and part choices, part parameters and column layout Altium keeps in them.

    A BomDoc has no designators or quantities (Altium computes those from the sheets when it opens the document), so these changes
    complement the ones above instead of replacing them."""
    old_boms = (old.boms if old else {}) or {}
    new_boms = (new.boms if new else {}) or {}
    changes: list[Change] = []
    for rel in sorted(old_boms.keys() | new_boms.keys(), key=str.casefold):
        name = posixpath.basename(rel)
        before = snapshot_text(old_boms[rel], rel) if old_boms.get(rel) else None
        after = snapshot_text(new_boms[rel], rel) if new_boms.get(rel) else None
        if before is None and after is None:
            continue
        for c in diff_snapshots(before, after):
            changes.append(Change(f"{name}: {c.section}", c.action, c.key, c.label, c.details))
    return changes


def summary(old: Bom | None, new: Bom | None) -> str:
    old, new = old or Bom(), new or Bom()
    return f"{old.parts} -> {new.parts} parts, {len(old.lines)} -> {len(new.lines)} BOM lines, {old.sheets} -> {new.sheets} sheets"

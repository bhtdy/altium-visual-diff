"""Detect renamed Altium documents that git itself reports as an unrelated delete + add.

Git's rename detection compares file bytes. Altium documents are compressed binaries (and usually LFS pointer
files in the repository), so a renamed board almost never looks similar enough. Instead, unmatched deleted
and added documents of the same kind are paired by what is *inside* them (components, nets, ...) and by name.
"""

from __future__ import annotations

import difflib
import os
from pathlib import PurePosixPath

from .altium import candidate_kind, snapshot_bytes
from .libraries import lib_kind
from .gitutil import FileChange, git, read_blob, read_worktree

# Sections that look alike in every document (rule defaults, primitive counts) or only encode coordinates (wires)
# would distort similarity.
_IGNORED_SECTIONS = {"primitives", "rules", "wires"}
CONTENT_THRESHOLD = 0.4
NAME_ONLY_THRESHOLD = 0.7
NAME_CONFIRMED_THRESHOLD = 0.8
NAME_CONFIRMED_MIN_CONTENT = 0.15


def untracked_documents(paths: list[str], cwd: str | os.PathLike | None = None) -> list[FileChange]:
    """Untracked (not ignored) Altium files; `git diff` never lists these."""
    out = git("ls-files", "--others", "--exclude-standard", "--full-name", "-z", "--", *paths, cwd=cwd)
    return [
        FileChange("A", name, None, None, None)
        for name in (f.decode() for f in out.split(b"\0") if f)
        if candidate_kind(name) is not None or lib_kind(name) is not None
    ]


def _signature(data: bytes | None, name: str):
    """What a document contains, independent of where things sit (so moved content still matches).

    Returns (loose, strict) item sets: `loose` knows components by designator only (survives library/part
    updates), `strict` also by what the part is (rejects unrelated documents that merely share R1, C1, ...).
    """
    if data is None:
        return None
    try:
        snapshot = snapshot_bytes(data, name)
    except Exception:
        return None
    loose, strict = set(), set()
    for section, entries in snapshot.items():
        if section in _IGNORED_SECTIONS:
            continue
        for key, entry in entries.items():
            if section == "components":
                designator = key.split("#")[0]
                props = entry["props"]
                loose.add((section, designator))
                strict.add((section, designator, props.get("library reference") or props.get("footprint")))
            else:
                item = (section, key.split(" @ ")[0])
                loose.add(item)
                strict.add(item)
    return frozenset(loose), frozenset(strict)


def _content_similarity(a, b) -> float | None:
    if a is None or b is None:
        return None
    scores = [len(x & y) / len(x | y) for x, y in zip(a, b) if x | y]
    return sum(scores) / len(scores) if scores else None


def _name_similarity(old: str, new: str) -> float:
    a, b = PurePosixPath(old).stem.lower(), PurePosixPath(new).stem.lower()
    return difflib.SequenceMatcher(None, a, b).ratio()


def _same_dir(old: str, new: str) -> bool:
    return PurePosixPath(old).parent == PurePosixPath(new).parent


def pair_renames(
    changes: list[FileChange],
    pool: list[FileChange],
    untracked: list[FileChange],
    visible_untracked: list[FileChange],
    root,
) -> list[FileChange]:
    """Return `changes` with matching delete/add pairs merged into a single renamed entry.

    `pool` is the complete (unfiltered) change list and `untracked` all untracked documents, so a pair is found
    even when a pathspec only names one of its two files. `changes` / `visible_untracked` are the filtered views
    that decide which pairs get reported.
    """
    added = [c for c in pool if c.status == "A" and not c.old_path] + [
        c for c in untracked if all(c.path != x.path for x in pool)
    ]
    deleted = [c for c in pool if c.status == "D"]
    if not added or not deleted:
        return changes

    cache: dict[tuple[str, str], tuple | None] = {}

    def signature(change: FileChange, deleted_side: bool):
        key = ("old" if deleted_side else "new", change.path)
        if key not in cache:
            try:
                data = read_blob(change.old_sha, root) if deleted_side else (
                    read_blob(change.new_sha, root) if change.new_sha else read_worktree(change.path, root)
                )
            except Exception:
                data = None
            cache[key] = _signature(data, change.path)
        return cache[key]

    scored: list[tuple[float, FileChange, FileChange]] = []
    for d in deleted:
        for a in added:
            if d.path == a.path or candidate_kind(d.path) is None or candidate_kind(d.path) != candidate_kind(a.path):
                continue
            name = _name_similarity(d.path, a.path)
            same = _same_dir(d.path, a.path)
            sig_d, sig_a = signature(d, True), signature(a, False)
            content = _content_similarity(sig_d, sig_a)

            if content is None:
                ok = name >= NAME_ONLY_THRESHOLD and same
                content = 0.0
            else:
                ok = content >= CONTENT_THRESHOLD or (
                    name >= NAME_CONFIRMED_THRESHOLD and same and content >= NAME_CONFIRMED_MIN_CONTENT
                )
            if ok:
                scored.append((content + 0.3 * name + (0.1 if same else 0.0), d, a))

    used_old: set[str] = set()
    used_new: set[str] = set()
    by_old: dict[str, FileChange] = {}
    by_new: dict[str, FileChange] = {}
    for _, d, a in sorted(scored, key=lambda s: -s[0]):
        if d.path in used_old or a.path in used_new:
            continue
        used_old.add(d.path)
        used_new.add(a.path)
        pair = FileChange("R", a.path, d.path, d.old_sha, a.new_sha)
        by_old[d.path] = by_new[a.path] = pair

    if not by_old:
        return changes

    result: list[FileChange] = []
    emitted: set[int] = set()

    def emit(pair: FileChange) -> None:
        if id(pair) not in emitted:
            emitted.add(id(pair))
            result.append(pair)

    for change in changes:
        pair = by_old.get(change.path) if change.status == "D" else by_new.get(change.path) if change.status == "A" else None
        if pair is not None:
            emit(pair)
        else:
            result.append(change)
    for extra in visible_untracked:
        pair = by_new.get(extra.path)
        if pair is not None:
            emit(pair)
    return result

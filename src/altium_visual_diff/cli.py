"""Command line interface: `altium-visual-diff <command>` (also reachable as `git altium <command>` inside Git repositories)."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import webbrowser
from pathlib import Path

from . import __version__
from .altium import NotAltiumError, candidate_kind, dump_snapshot, render_pair, snapshot_bytes
from .gitutil import GitError, changed_files, config_set, git, git_dir, read_sides, repo_root, resolve_lfs
from .libraries import HEADER, MAX_PARTS, PartName, changed_parts, lib_kind, library_text, render_part_pair, with_text_snapshots
from .report import FileReport, build_error_report, compose_file_report, write_file_report, write_index
from .cache import ReportCache, content_id, make_key
from .rendercache import RenderStore
from .textdocs import normalized_text, text_kind
from . import svnutil
from .renames import pair_renames, untracked_documents

LFS_DIFF_PATTERNS = ["*.SchDoc", "*.PcbDoc", "*.SchLib", "*.PcbLib"]  # handled by altium-visual-diff's diff driver
LFS_PLAIN_PATTERNS = ["*.IntLib", "*.PcbDwf", "*.step", "*.stp"]
NULL_FILES = {"/dev/null", "nul", "NUL"}


def _tool_command() -> str:
    return f'"{Path(sys.executable).as_posix()}" -m altium_visual_diff'


# --------------------------------------------------------------------------- init


def _update_gitattributes(path: Path, desired: dict[str, str]) -> list[str]:
    """Set `pattern attrs` lines, replacing an existing line for the same pattern."""
    existing = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    newline = "\r\n" if path.exists() and "\r\n" in path.read_text(encoding="utf-8") else "\n"
    touched = []
    seen = set()
    result = []
    for line in existing:
        pattern = line.split(None, 1)[0] if line.strip() and not line.lstrip().startswith("#") else None
        if pattern in desired:
            new_line = f"{pattern} {desired[pattern]}"
            if new_line != line:
                touched.append(new_line)
            result.append(new_line)
            seen.add(pattern)
        else:
            result.append(line)
    for pattern, attrs in desired.items():
        if pattern not in seen:
            result.append(f"{pattern} {attrs}")
            touched.append(f"{pattern} {attrs}")
    if touched:
        path.write_text(newline.join(result) + newline, encoding="utf-8")
    return touched


def cmd_init(args: argparse.Namespace) -> int:
    root = repo_root()
    scope = "--global" if args.global_config else "--local"
    use_lfs = not args.no_lfs

    desired = {}
    for pattern in LFS_DIFF_PATTERNS:
        desired[pattern] = "filter=lfs diff=altium merge=lfs -text" if use_lfs else "diff=altium -merge -text"
    if use_lfs:
        for pattern in LFS_PLAIN_PATTERNS:
            desired[pattern] = "filter=lfs diff=lfs merge=lfs -text"
    for pattern in args.lfs_pattern or []:
        desired[pattern] = "filter=lfs diff=lfs merge=lfs -text"
    # Legacy Altium extensions, and library patterns spelled differently (*.schlib), already routed through LFS get the Altium diff driver too.
    attributes = root / ".gitattributes"
    existing = attributes.read_text(encoding="utf-8").splitlines() if attributes.exists() else []
    for line in existing:
        parts = line.split()
        if parts and parts[0].lower() in ("*.sch", "*.pcb", "*.schlib", "*.pcblib"):
            desired[parts[0]] = (
                "filter=lfs diff=altium merge=lfs -text" if "filter=lfs" in parts else "diff=altium -merge -text"
            )

    if use_lfs:
        lfs = subprocess.run(["git", "lfs", "install", "--local"], cwd=root, capture_output=True, text=True)
        if lfs.returncode != 0:
            print(f"warning: `git lfs install` failed ({lfs.stderr.strip() or 'git-lfs not installed?'})", file=sys.stderr)
        else:
            print("Git LFS enabled for this repository.")

    touched = _update_gitattributes(root / ".gitattributes", desired)
    for line in touched:
        print(f"  .gitattributes: {line}")
    if not touched:
        print(".gitattributes already up to date.")

    cmd = _tool_command()
    config_set("diff.altium.textconv", f"{cmd} textconv", scope, cwd=root)
    config_set("diff.altium.cachetextconv", "true", scope, cwd=root)
    config_set("difftool.altium.cmd", f'{cmd} difftool "$LOCAL" "$REMOTE" "$MERGED"', scope, cwd=root)
    config_set("difftool.altium.trustExitCode", "true", scope, cwd=root)
    has_alias = bool(git("config", "--get", "alias.altium", cwd=root, check=False).strip())
    if not has_alias:
        config_set("alias.altium", f"!{cmd}", scope, cwd=root)
        print("Configured a `git altium` alias for this repo (run `register` once to enable it everywhere).")
    print("Configured diff driver `altium`:")
    print("  git diff                 -> readable text summaries of SchDoc/PcbDoc changes")
    print("  git altium diff [REV]    -> diff report in your browser")
    print("  git difftool -t altium   -> diff through git difftool")
    if use_lfs:
        print("\nExisting committed Altium files are not rewritten. To move history/files into LFS run e.g.:")
        print('  git lfs migrate import --include="*.SchDoc,*.PcbDoc" --everything')
    return 0


# --------------------------------------------------------------------------- reports


def _open(path: Path, no_open: bool) -> None:
    print(f"Report: {path}")
    if not no_open and not os.environ.get("ALTIUM_VCS_NO_OPEN"):
        webbrowser.open(path.as_uri())


def _prepare_out_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for old in list(path.glob("file-*.html")) + list(path.glob("index.html")):
        old.unlink()
    return path


RUNS_TO_KEEP = 20
RECENT_SECONDS = 600  # a run this young may still be open in a tab


def _run_dir(base: Path) -> Path:
    """A folder of its own for this run. Every diff used to reuse one folder and wipe the previous report, so its pages (and the
    link back to its file list) vanished or showed another diff as soon as a second diff was started."""
    base.mkdir(parents=True, exist_ok=True)
    legacy = [p for pattern in ("file-*.html", "index.html", "theme.js") for p in base.glob(pattern)]
    for p in legacy:
        p.unlink(missing_ok=True)
    runs = sorted((p for p in base.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", p.name)), key=lambda p: p.name)
    now = time.time()
    for old in runs[: max(0, len(runs) - (RUNS_TO_KEEP - 1))]:
        try:
            if now - old.stat().st_mtime > RECENT_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    return base / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4])


def _write_theme(out_dir: Path) -> None:
    """theme.js is written per run (not cached with the pages) so the configured theme applies to cached reports too."""
    theme = os.environ.get("ALTIUM_VCS_THEME", "auto").strip().lower()
    if theme not in ("dark", "light", "auto"):
        theme = "auto"
    (out_dir / "theme.js").write_text(f"window.ALTIUM_VCS_THEME = '{theme}';\n", encoding="utf-8")


_STORES: dict[str, RenderStore] = {}


def _render_store(cache_root: Path | None) -> RenderStore | None:
    """One store per repository for the life of the process (the long-lived worker keeps its memory cache warm across requests)."""
    if cache_root is None or os.environ.get("ALTIUM_VCS_NO_CACHE") == "1":
        return None
    directory = cache_root.parent / "altium-render-cache"
    key = str(directory)
    if key not in _STORES:
        _STORES[key] = RenderStore(directory)
    return _STORES[key]


def _expand_libraries(entries, cache: ReportCache | None = None):
    """Replace each changed library by one entry per changed footprint/symbol (a diff of a whole library is unreadable)."""
    for entry in entries:
        label, status, name, loader, *rest = entry
        if lib_kind(name) is None:
            yield entry
            continue
        try:
            old, new = loader()
            ids = (content_id(old), content_id(new))
            parts = cache.load_parts(*ids) if cache else None
            if parts is None:
                parts = changed_parts(old, new)
                if cache:
                    cache.store_parts(*ids, parts)
        except Exception as exc:
            print(f"[{label}] error: {exc}", file=sys.stderr)
            yield (label, status, name, _raise(exc))
            continue
        if not parts:
            print(f"[{label}] no component changed", file=sys.stderr)
            continue
        if len(parts) > MAX_PARTS:
            print(f"[{label}] {len(parts)} components changed; showing the first {MAX_PARTS}", file=sys.stderr)
        for part, part_status in parts[:MAX_PARTS]:
            shown = "library header" if part == HEADER else part
            yield (f"{label} \u203a {shown}", part_status, PartName(name, part), (lambda o=old, n=new: (o, n)), ids)


def _raise(exc: Exception):
    def loader():
        raise exc

    return loader


def _build_reports(entries, out_dir: Path, cache_root: Path | None = None, first_index: int = 1) -> list[FileReport]:
    """Renders each entry (label, status, name, loader[, identity]) into pages file-N.html (N from ``first_index``) in ``out_dir``.

    loader() -> (old_bytes|None, new_bytes|None). identity is an optional (old_id, new_id) pair (git blob ids) that lets a
    cached page be reused without reading the documents at all. Libraries are expanded into one entry per changed component.
    Returns the reports; writing the index and opening it is the caller's business."""
    cache = ReportCache.open(cache_root)
    store = _render_store(cache_root)
    reports: list[FileReport] = []
    for i, (label, status, name, loader, *rest) in enumerate(_expand_libraries(entries, cache), 1):
        print(f"[{i}] {label} ...", file=sys.stderr, flush=True)
        part = getattr(name, "part", None)
        try:
            key = make_key(label, status, name, *rest[0]) if cache and rest and rest[0] else None
            hit = cache.load(key) if key else None
            if hit is None:
                old_bytes, new_bytes = loader()
                if cache and key is None:
                    key = make_key(label, status, name, content_id(old_bytes), content_id(new_bytes))
                    hit = cache.load(key)
            if hit is not None:
                print("    cached", file=sys.stderr, flush=True)
                report, page = hit
            else:
                if part is not None:
                    old, new = render_part_pair(old_bytes, new_bytes, str(name), part, store)
                else:
                    old, new = render_pair(old_bytes, new_bytes, name, store)
                report, page = compose_file_report(label, status, old, new)
                if part is not None and report.identical:
                    # Nothing drawn or listed differs; look at the stored bytes (3D models, properties no drawing shows)
                    old, new = with_text_snapshots((old, new), old_bytes, new_bytes, part)
                    report, page = compose_file_report(label, status, old, new)
                if cache and key:
                    cache.store(key, report, page)
            if part is not None and report.identical:
                print("    only metadata differs, not shown", file=sys.stderr)
                continue
            reports.append(write_file_report(report, page, first_index + len(reports), out_dir))
        except NotAltiumError as exc:
            print(f"    skipped: {exc}", file=sys.stderr)
        except Exception as exc:  # keep going; one bad file should not hide the others
            print(f"    error: {exc}", file=sys.stderr)
            reports.append(build_error_report(label, status, str(exc), first_index + len(reports), out_dir))
    return reports


def _generate(entries, out_dir: Path, subtitle: str, no_open: bool, cache_root: Path | None = None, extra=None) -> int:
    """entries: see _build_reports. ``extra(out_dir, first_index)`` may return more reports (the project BOMs) to list after the documents."""
    _prepare_out_dir(out_dir)
    _write_theme(out_dir)
    reports = _build_reports(entries, out_dir, cache_root)
    if extra is not None:
        reports += extra(out_dir, len(reports) + 1)
    index = write_index(reports, out_dir, subtitle)
    if not reports:
        print("No Altium documents changed.")
        return 0
    if all(r.identical for r in reports):
        for r in reports:
            print(f"{r.label}: no differences (file content changed only)")
        return 0
    target = out_dir / reports[0].page if len(reports) == 1 else index
    _open(target, no_open)
    return 0


def _compares_worktree(args: argparse.Namespace) -> bool:
    """True when `git diff` would compare against the working tree (so untracked files could be renames)."""
    return not args.cached and len(args.revs) <= 1 and not any(".." in r for r in args.revs)


def _changes_with_renames(args: argparse.Namespace, root: Path):
    """changed_files() plus renames git cannot see (compressed/LFS documents, renames across commits, untracked targets)."""
    base = (["--cached"] if args.cached else []) + args.revs
    paths = args.paths or []
    changes = changed_files(base + (["--", *paths] if paths else []))

    # A rename shows up as a deleted + an added document. Without either there is nothing to pair, and the extra git
    # calls (the unfiltered change list, untracked files) are not free: skip them in the common all-modified case.
    has_added = any(c.status == "A" for c in changes)
    has_deleted = any(c.status == "D" for c in changes)
    if paths:
        needs_pairing = has_added or has_deleted or not changes
    else:
        needs_pairing = has_deleted
    if not needs_pairing:
        return changes

    pool = changed_files(base) if paths else changes
    untracked = visible = []
    if _compares_worktree(args):
        untracked = untracked_documents([], cwd=root)
        visible = untracked_documents(paths) if paths else untracked
    return pair_renames(changes, pool, untracked, visible, root)


def _svn_changes(args: argparse.Namespace, root: Path):
    """Subversion: changed_files() plus renames (a moved document is a deleted plus an added one for `svn diff`)."""
    changes = svnutil.changed_files(args.revs, args.paths, cwd=root)
    has_added = any(c.status == "A" for c in changes)
    has_deleted = any(c.status == "D" for c in changes)
    if not ((has_added or has_deleted or not changes) if args.paths else has_deleted):
        return changes
    pool = svnutil.changed_files(args.revs, None, cwd=root) if args.paths else changes
    return pair_renames(changes, pool, [], [], root)


def _plan(args: argparse.Namespace):
    """(root, changes, subtitle, output directory, cache root) of a diff command line, for git or Subversion."""
    if svnutil.detect_vcs() == "svn":
        if args.cached:
            raise svnutil.SvnError("--cached is a git option; Subversion has no staging area.")
        root = svnutil.find_wc_root()
        if root is None:
            raise svnutil.SvnError("Not inside a Subversion working copy.")
        frm, to = svnutil.split_revs(args.revs)
        state = svnutil.state_dir(root)
        subtitle = "svn diff -r " + (frm if to is None else f"{frm}:{to}") + (" (against the working copy)" if to is None else "")
        return root, _svn_changes(args, root), subtitle, state / "altium-diff", state / "altium-diff-cache"
    root = repo_root()
    diff_args = ["--cached"] if args.cached else []
    diff_args += args.revs
    if args.paths:
        diff_args += ["--", *args.paths]
    subtitle = "git diff " + " ".join(diff_args) if diff_args else "git diff (working tree vs index)"
    return root, _changes_with_renames(args, root), subtitle, git_dir() / "altium-diff", git_dir() / "altium-diff-cache"


def cmd_diff(args: argparse.Namespace) -> int:
    root, changes, subtitle, out_dir, cache_root = _plan(args)
    out_dir = Path(args.out) if args.out else _run_dir(out_dir)
    entries = [(c.label, c.status, c.path, (lambda c=c: read_sides(c, root)), _identity(c, root)) for c in changes]
    extra = None
    if getattr(args, "bom", False):
        if args.cached:
            print("--bom is ignored with --cached (the staged BOM is not compared).", file=sys.stderr)
        else:
            extra = lambda directory, first: _bom_reports(args, args.bom_in or ["."], directory, first, only_changed=True)
    return _generate(entries, out_dir, subtitle, args.no_open, cache_root, extra)


def _document_text(data: bytes, name: str) -> list[str]:
    if text_kind(name):
        try:
            return normalized_text(data, name)
        except NotAltiumError:
            return []
    try:
        text = library_text(data, name) if lib_kind(name) else dump_snapshot(snapshot_bytes(data, name))
    except NotAltiumError:
        return []
    except Exception as exc:
        text = f"[could not parse document: {exc}]\n"
    return text.splitlines()


def cmd_textdiff(args: argparse.Namespace) -> int:
    """Unified diff of the readable text form of the changed documents (what `git diff` shows through the textconv driver)."""
    import difflib

    sys.stdout.reconfigure(encoding="utf-8")
    root, changes, _, _, _ = _plan(args)
    if not changes:
        print("(no textual differences)")
        return 0
    for change in changes:
        old, new = read_sides(change, root)
        before = _document_text(old, change.path) if old is not None else []
        after = _document_text(new, change.path) if new is not None else []
        print(f"--- a/{change.old_path or change.path}\n+++ b/{change.path}")
        body = list(difflib.unified_diff(before, after, lineterm="", n=3))[2:]
        print("\n".join(body) if body else "(no textual differences)")
    return 0


def cmd_svn_init(args: argparse.Namespace) -> int:
    """Prepare a Subversion working copy for Altium files: exclusive locking (svn:needs-lock) instead of merging binaries."""
    root = svnutil.find_wc_root()
    if root is None:
        raise svnutil.SvnError("Not inside a Subversion working copy.")
    files = svnutil.needs_lock_files(root)
    if files:
        svnutil.set_needs_lock(root, files)
        print(f"Set svn:needs-lock on {len(files)} Altium file(s); commit to share the change:")
        for name in files[:20]:
            print(f"  {name}")
        if len(files) > 20:
            print(f"  ... and {len(files) - 20} more")
    else:
        print("All versioned Altium files already have svn:needs-lock.")
    if args.auto_props:
        added = svnutil.enable_auto_props()
        print("Client config updated (new Altium files get svn:needs-lock when added): " + ", ".join(added) if added else "Client config already has the Altium auto-props.")
    else:
        print("Tip: `altium-visual-diff svn-init --auto-props` also makes `svn add` set it on new Altium files.")
    return 0


def _identity(change, root: Path) -> tuple[str, str] | None:
    """
    Ids of both sides for the page cache: git blob ids, or a hash of the file for a side that comes from the working tree.
    Knowing them up front means a cached page can be served without reading either document (or asking git for the old one).
    """
    if change.status == "D":
        new_id = "-"
    elif change.new_sha:
        new_id = change.new_sha
    else:
        try:
            new_id = "wt:" + content_id((root / change.path).read_bytes())
        except OSError:
            return None
    return (change.old_sha or "-", new_id)


def _read_side(path: str) -> bytes | None:
    if path in NULL_FILES or not os.path.exists(path):
        return None
    data = Path(path).read_bytes()
    try:
        return resolve_lfs(data, cwd=Path(path).resolve().parent)
    except GitError:
        return data


def _default_out(name: str) -> Path:
    try:
        return git_dir() / name
    except GitError:
        return Path(tempfile.gettempdir()) / name


def cmd_compare(args: argparse.Namespace) -> int:
    name = args.new if args.new not in NULL_FILES else args.old
    status = "M" if _read_side(args.old) is not None and _read_side(args.new) is not None else ("A" if _read_side(args.old) is None else "D")
    old_name, new_name = Path(args.old).name, Path(args.new).name
    if old_name == new_name and args.old not in NULL_FILES and args.new not in NULL_FILES:
        label = f"{new_name} ({Path(args.old).parent.name or args.old} -> {Path(args.new).parent.name or args.new})"
    else:
        label = f"{old_name} -> {new_name}"
    entries = [(label, status, name, lambda: (_read_side(args.old), _read_side(args.new)))]
    subtitle = f"{args.old}  ->  {args.new}"
    return _generate(entries, Path(args.out) if args.out else _run_dir(_default_out("altium-diff")), subtitle, args.no_open, _default_out("altium-diff-cache"))


def _bom_sides(args: argparse.Namespace):
    """(vcs, root, old side, new side, output folder, cache folder) of a bom-diff command line."""
    from .bomdiff import Side

    revs = list(args.revs)
    if svnutil.detect_vcs() == "svn":
        root = svnutil.find_wc_root()
        if root is None:
            raise svnutil.SvnError("Not inside a Subversion working copy.")
        frm, to = svnutil.split_revs(revs)

        def number(rev: str | None) -> str | None:
            if rev is None:
                return None
            rev = svnutil.normalize_rev(rev)
            return rev if rev.isdigit() or rev in ("BASE", "HEAD") else svnutil.resolve_rev(root, rev)

        state = svnutil.state_dir(root)
        return "svn", root, Side("svn", root, number(frm)), Side("svn", root, number(to)), state / "altium-diff", state / "altium-diff-cache"

    root = repo_root()
    if len(revs) == 1 and ".." in revs[0]:
        left, _, right = revs[0].partition("..")
        revs = [left or "HEAD", right or "HEAD"]
    if len(revs) > 2:
        raise GitError("Give at most two revisions.")
    old, new = (revs[0] if revs else "HEAD"), (revs[1] if len(revs) == 2 else None)
    return "git", root, Side("git", root, old), Side("git", root, new), git_dir() / "altium-diff", git_dir() / "altium-diff-cache"


def _bom_reports(args: argparse.Namespace, targets: list[str], out_dir: Path, first_index: int = 1, only_changed: bool = False) -> list[FileReport]:
    """Writes the BOM comparison pages of the projects at ``targets`` (project files or folders) and returns their reports."""
    from . import bomdiff
    from .report import compose_bom_report

    vcs, root, old_side, new_side, _, cache_root = _bom_sides(args)
    root = Path(root).resolve()
    projects: list[str] = []
    for target in targets:
        path = Path(target).resolve()
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            raise GitError(f"{target} is outside the working copy {root}")
        if path.suffix.lower() == ".prjpcb":
            projects.append(rel)
            continue
        if path.is_file():  # e.g. a document picked in the repository browser: look at the project folder around it
            rel = Path(rel).parent.as_posix()
        projects += old_side.project_files(rel) + new_side.project_files(rel)
    projects = sorted(set(projects), key=str.casefold)
    if not projects:
        print("No Altium project (.PrjPcb) found.", file=sys.stderr)
        return []

    cache = ReportCache.open(cache_root)
    reports: list[FileReport] = []
    for project in projects:
        label = f"{project} (BOM)"
        print(f"[{first_index + len(reports)}] {label} ...", file=sys.stderr, flush=True)
        try:
            old_in, new_in = bomdiff.gather(old_side, project), bomdiff.gather(new_side, project)
            if old_in.project is None and new_in.project is None:
                continue
            status = "A" if old_in.project is None else ("D" if new_in.project is None else "M")
            key = make_key(label, status, project + "|bom", old_in.digest, new_in.digest) if cache else None
            hit = cache.load(key) if key else None
            if hit is not None:
                print("    cached", file=sys.stderr, flush=True)
                report, page = hit
            else:
                old_bom = bomdiff.build_bom(old_in, new_in) if old_in.project is not None else None
                new_bom = bomdiff.build_bom(new_in, old_in) if new_in.project is not None else None
                for side, bom in ((old_side, old_bom), (new_side, new_bom)):
                    if bom is not None and bom.missing:
                        print(f"    {side.label}: sheets not found: {', '.join(bom.missing)}", file=sys.stderr)
                rows = bomdiff.compare(old_bom, new_bom)
                report, page = compose_bom_report(label, status, rows, bomdiff.changes_of(rows), bomdiff.summary(old_bom, new_bom))
                if cache and key:
                    cache.store(key, report, page)
            if only_changed and report.identical:
                print("    BOM unchanged, not listed", file=sys.stderr)
                continue
            reports.append(write_file_report(report, page, first_index + len(reports), out_dir))
        except NotAltiumError as exc:
            print(f"    skipped: {exc}", file=sys.stderr)
        except Exception as exc:  # one project that cannot be read must not hide the others
            print(f"    error: {exc}", file=sys.stderr)
            reports.append(build_error_report(label, "M", str(exc), first_index + len(reports), out_dir))
    return reports


def cmd_bom_diff(args: argparse.Namespace) -> int:
    """Compare the bill of materials of a project (or of every project below a folder) between two revisions."""
    _, _, old_side, new_side, base, _ = _bom_sides(args)
    out_dir = Path(args.out) if args.out else _run_dir(base)
    _prepare_out_dir(out_dir)
    _write_theme(out_dir)
    reports = _bom_reports(args, args.paths or ["."], out_dir)
    if not reports:
        print("No Altium project found.")
        return 0
    index = write_index(reports, out_dir, f"BOM: {old_side.label} -> {new_side.label}")
    if all(r.identical for r in reports):
        for r in reports:
            print(f"{r.label}: no differences")
        return 0
    _open(out_dir / reports[0].page if len(reports) == 1 else index, args.no_open)
    return 0


def _is_altium_path(path: str) -> bool:
    return candidate_kind(path) is not None or bool(lib_kind(path)) or bool(text_kind(path))


def cmd_difftool(args: argparse.Namespace) -> int:
    """Entry point of `git difftool -t altium`: git runs it once per file, so calls of one run share a session (see difftool.py)."""
    from . import difftool

    shown = args.merged or args.remote
    supported = any(_is_altium_path(p) for p in (shown, args.remote, args.local))
    marks = difftool.counters()
    base = _default_out("altium-difftool")
    session, created = None, False
    if marks and marks[1] > 1:
        try:
            session, created = difftool.attach(base, lambda: _run_dir(base), _is_altium_path, *marks)
        except Exception as exc:  # without a session every file simply gets a report of its own
            print(f"altium-visual-diff: no difftool session ({exc})", file=sys.stderr)
    if session is not None and created:
        _write_theme(session.directory)
        session.save()
        _open(session.directory / "index.html", args.no_open)
    try:
        if not supported:
            print(f"altium-visual-diff: skipping non-Altium file {shown}", file=sys.stderr)
            return 0
        old, new = _read_side(args.local), _read_side(args.remote)
        status = "M" if old is not None and new is not None else ("A" if old is None else "D")
        entries = [(shown, status, shown, lambda: (old, new))]
        cache_root = _default_out("altium-diff-cache")
        if session is None:
            out_dir = base / re.sub(r"[^\w.-]+", "_", shown)
            return _generate(entries, out_dir, "git difftool", args.no_open, cache_root)
        session.begin(shown)
        try:
            session.finish(shown, _build_reports(entries, session.directory, cache_root, session.next_page))
        except Exception as exc:
            print(f"    error: {exc}", file=sys.stderr)
            session.fail(shown, str(exc))
        return 0
    finally:
        if session is not None:
            session.call_done(*marks)


def _tree_size(path: Path) -> tuple[int, int]:
    """(bytes, files) below a folder."""
    size = files = 0
    for dirpath, _, names in os.walk(path):
        for name in names:
            try:
                size += os.path.getsize(os.path.join(dirpath, name))
                files += 1
            except OSError:
                pass
    return size, files


def cmd_clean(args: argparse.Namespace) -> int:
    """Delete the diff reports this tool generated for the repository (with --cache also the caches that make repeated diffs fast)."""
    if svnutil.detect_vcs() == "svn":
        root = svnutil.find_wc_root()
        if root is None:
            raise svnutil.SvnError("Not inside a Subversion working copy.")
        base = svnutil.state_dir(root)
    else:
        base = git_dir()

    def remove(name: str) -> tuple[int, int, int]:
        """(entries, bytes, files left behind) of one folder that was removed."""
        path = base / name
        if not path.is_dir():
            return 0, 0, 0
        entries = sum(1 for _ in path.iterdir())
        size, files = _tree_size(path)
        shutil.rmtree(path, ignore_errors=True)
        _, left = _tree_size(path) if path.exists() else (0, 0)
        return entries, size, left

    reports = [remove(name) for name in ("altium-diff", "altium-difftool")]
    count, size, left = sum(r[0] for r in reports), sum(r[1] for r in reports), sum(r[2] for r in reports)
    if count:
        print(f"Deleted {count} diff report folder{'s' if count != 1 else ''} ({size / 1048576:.1f} MB) from {base}.")
    else:
        print("There are no diff reports to delete.")
    if args.cache:
        caches = [remove(name) for name in ("altium-diff-cache", "altium-render-cache")]
        cache_size, cache_left = sum(c[1] for c in caches), sum(c[2] for c in caches)
        left += cache_left
        print(f"Deleted the caches ({cache_size / 1048576:.1f} MB); the next diffs take longer while they are rebuilt." if cache_size else "There were no caches to delete.")
    if left:
        print(f"{left} file{'s' if left != 1 else ''} could not be deleted (still open in a browser?).")
    if count:
        print("Report pages that are still open in a browser stop working.")
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    """Make `git altium ...` work in every repo without putting anything on PATH."""
    git("config", "--global", "alias.altium", f"!{_tool_command()}")
    print("Registered global git alias `altium`; `git altium <command>` works in any repository.")
    return 0


def cmd_textconv(args: argparse.Namespace) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    data = resolve_lfs(Path(args.file).read_bytes(), cwd=os.getcwd())
    try:
        text = library_text(data, args.file) if lib_kind(args.file) else dump_snapshot(snapshot_bytes(data, args.file))
    except NotAltiumError:
        # Same extension, different tool (e.g. Eagle .sch): show the file unchanged.
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        return 0
    except Exception as exc:
        # Never break `git diff`; fall back to a stable marker.
        text = f"[altium-visual-diff: could not parse document: {exc}]\n"
    sys.stdout.write(text)
    return 0


# --------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="altium-visual-diff", description="Visual and textual diffs of Altium Designer files for Git (with Git LFS) and Subversion.")
    p.add_argument("--version", action="version", version=f"altium-visual-diff {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    reg = sub.add_parser("register", help="register the global `git altium` alias (run once after installing)")
    reg.set_defaults(func=cmd_register)

    init = sub.add_parser("init", help="configure .gitattributes, Git LFS and the diff driver for this repo")
    init.add_argument("--no-lfs", action="store_true", help="do not route Altium files through Git LFS")
    init.add_argument("--global", dest="global_config", action="store_true", help="write git config globally")
    init.add_argument("--lfs-pattern", action="append", help="additional pattern to track with LFS (repeatable)")
    init.set_defaults(func=cmd_init)

    diff = sub.add_parser("diff", help="diff of changed schematics/PCBs (accepts git diff style revisions)")
    diff.add_argument("--cached", "--staged", action="store_true")
    diff.add_argument("--out", help="output directory (default: a new folder under <git-dir>/altium-diff for each run)")
    diff.add_argument("--no-open", action="store_true", help="do not open the report in a browser")
    diff.add_argument("--bom", action="store_true", help="also compare the bill of materials of the projects (only those whose BOM differs are listed)")
    diff.add_argument("--bom-in", action="append", help="folder or project file whose projects --bom compares (repeatable; default: the whole repository)")
    diff.add_argument("revs", nargs="*", help="revisions, e.g. HEAD~1 or main..feature; put paths after --")
    diff.set_defaults(func=cmd_diff, paths=[])

    bom = sub.add_parser("bom-diff", help="compare the bill of materials of a project between two revisions (paths after --)")
    bom.add_argument("--out", help="output directory (default: a new folder under <git-dir>/altium-diff for each run)")
    bom.add_argument("--no-open", action="store_true", help="do not open the report in a browser")
    bom.add_argument("revs", nargs="*", help="revisions: none = HEAD (BASE for Subversion) vs the working tree, one = it vs the working tree, two = between them")
    bom.set_defaults(func=cmd_bom_diff, paths=[])

    textdiff = sub.add_parser("textdiff", help="text form diff of changed documents (accepts the same revisions as diff; used for Subversion)")
    textdiff.add_argument("--cached", "--staged", action="store_true")
    textdiff.add_argument("revs", nargs="*")
    textdiff.set_defaults(func=cmd_textdiff, paths=[], out=None, no_open=True)

    svn_init = sub.add_parser("svn-init", help="Subversion: set svn:needs-lock on Altium files (exclusive locking)")
    svn_init.add_argument("--auto-props", action="store_true", help="also configure the svn client so new Altium files get it on `svn add`")
    svn_init.set_defaults(func=cmd_svn_init)

    compare = sub.add_parser("compare", help="diff of two files on disk")
    compare.add_argument("old")
    compare.add_argument("new")
    compare.add_argument("--out")
    compare.add_argument("--no-open", action="store_true")
    compare.set_defaults(func=cmd_compare)

    tool = sub.add_parser("difftool", help="entry point for `git difftool -t altium`")
    tool.add_argument("local")
    tool.add_argument("remote")
    tool.add_argument("merged", nargs="?")
    tool.add_argument("--no-open", action="store_true")
    tool.set_defaults(func=cmd_difftool)

    tc = sub.add_parser("textconv", help="print a text summary of a document (used by git diff)")
    tc.add_argument("file")
    tc.set_defaults(func=cmd_textconv)

    clean = sub.add_parser("clean", help="delete the diff reports generated for this repository")
    clean.add_argument("--cache", action="store_true", help="also delete the caches (repeated diffs are slower until they are rebuilt)")
    clean.set_defaults(func=cmd_clean)

    serve = sub.add_parser("serve", help="keep a warm worker process for local clients (the Altium extension starts it)")
    serve.add_argument("--idle-minutes", type=float, default=45.0, help="exit after this long without requests")
    serve.add_argument("--parent-pid", type=int, default=0, help="exit when this process is gone")
    serve.set_defaults(func=cmd_serve)
    return p


def cmd_serve(args: argparse.Namespace) -> int:
    from .worker import serve

    return serve(args.idle_minutes, args.parent_pid)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    paths: list[str] = []
    if argv and argv[0] in ("diff", "textdiff", "bom-diff") and "--" in argv:
        split = argv.index("--")
        argv, paths = argv[:split], argv[split + 1 :]
    args = build_parser().parse_args(argv)
    if args.command in ("diff", "bom-diff"):
        args.paths = paths
    prefix = os.environ.get("GIT_PREFIX")
    if prefix:
        os.chdir(Path(repo_root()) / prefix)
    try:
        return args.func(args)
    except GitError as exc:
        print(f"altium-visual-diff: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

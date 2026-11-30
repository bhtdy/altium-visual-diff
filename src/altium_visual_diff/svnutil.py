"""Subversion backend: which Altium documents changed between revisions (or against the working copy) and their contents.

It mirrors what gitutil does for git. File contents are identified as ``svn:<repository uuid>:<revision>:<path>`` (where gitutil uses
blob ids), so the report and render caches, rename pairing and library diffs work unchanged. SVN has no LFS: binary files are stored
as they are.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path

from .altium import candidate_kind
from .gitutil import FileChange
from .libraries import lib_kind
from .textdocs import text_kind

PREFIX = "svn:"
KEYWORDS = {"HEAD", "BASE", "COMMITTED", "PREV"}


class SvnError(RuntimeError):
    pass


def is_svn_identity(value: str | None) -> bool:
    return bool(value) and value.startswith(PREFIX)


# --------------------------------------------------------------------------- running svn


@lru_cache(maxsize=1)
def svn_exe() -> str:
    """The svn client: ALTIUM_VCS_SVN, then PATH, then the usual install folders."""
    env = os.environ.get("ALTIUM_VCS_SVN")
    if env and Path(env).is_file():
        return env
    found = shutil.which("svn")
    if found:
        return found
    roots = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs")]
    for root in filter(None, roots):
        for relative in (r"TortoiseSVN\bin\svn.exe", r"SlikSvn\bin\svn.exe", r"VisualSVN\bin\svn.exe", r"Subversion\bin\svn.exe", r"Apache-Subversion\bin\svn.exe"):
            candidate = Path(root) / relative
            if candidate.is_file():
                return str(candidate)
    raise SvnError("svn.exe was not found. Install a Subversion command line client (TortoiseSVN with the command line tools, SlikSVN, VisualSVN) or set ALTIUM_VCS_SVN.")


def svn(*args: str, cwd: str | os.PathLike | None = None, check: bool = True, input: bytes | None = None) -> bytes:
    command = [svn_exe(), "--non-interactive", *args]
    proc = subprocess.run(command, cwd=cwd, input=input, capture_output=True)
    if check and proc.returncode != 0:
        raise SvnError(f"svn {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


# --------------------------------------------------------------------------- working copy


def find_wc_root(start: str | os.PathLike | None = None) -> Path | None:
    """The working copy root above ``start`` (the folder holding the .svn directory), or None."""
    here = Path(start).resolve() if start is not None else Path.cwd()
    for directory in (here, *here.parents):
        if (directory / ".svn").is_dir():
            return _topmost(directory)
    return None


def _topmost(directory: Path) -> Path:
    # Subversion 1.6 and older kept a .svn folder in every directory; newer ones only at the root.
    top = directory
    for parent in directory.parents:
        if (parent / ".svn").is_dir():
            top = parent
        else:
            break
    return top


@lru_cache(maxsize=32)
def _info(root: str) -> dict[str, str]:
    out = svn("info", "--xml", root).decode("utf-8", "replace")
    entry = ET.fromstring(out).find("entry")
    if entry is None:
        raise SvnError(f"{root} is not a Subversion working copy")
    repository = entry.find("repository")
    return {
        "url": (entry.findtext("url") or "").strip(),
        "root": (repository.findtext("root") if repository is not None else "") or "",
        "uuid": (repository.findtext("uuid") if repository is not None else "") or "",
        "revision": entry.get("revision") or "",
    }


def wc_uuid(root: str | os.PathLike) -> str:
    return _info(str(Path(root).resolve()))["uuid"]


def state_dir(root: str | os.PathLike) -> Path:
    """Where reports and caches live (the .svn folder is Subversion's own, so nothing is written there)."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "AltiumVcs" / "svn"
    digest = hashlib.sha1(str(Path(root).resolve()).lower().encode("utf-8")).hexdigest()[:12]
    path = base / digest
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------------------- revisions


def normalize_rev(text: str) -> str:
    """``r123`` -> ``123``; HEAD/BASE/COMMITTED/PREV upper-cased; numbers and {dates} as given."""
    value = text.strip()
    if re.fullmatch(r"[rR]\d+", value):
        return value[1:]
    if value.upper() in KEYWORDS:
        return value.upper()
    return value


def resolve_rev(root: str | os.PathLike, rev: str) -> str:
    """A revision number. HEAD (asks the server), BASE, COMMITTED and PREV are relative to the working copy root."""
    rev = normalize_rev(rev)
    if rev.isdigit():
        return rev
    root = str(Path(root).resolve())

    def info(*extra: str, item: str = "revision") -> str:
        out = svn("info", "--show-item", item, *extra, root).decode().strip()
        if not out.isdigit():
            raise SvnError(f"cannot resolve revision {rev}")
        return out

    if rev == "HEAD":
        return info("-r", "HEAD")
    if rev == "BASE":
        return info()

    def committed() -> int:
        # The newest revision of the repository that touched anything below the root.
        out = svn("log", "--xml", "-l", "1", "-r", "HEAD:1", root).decode("utf-8", "replace")
        entry = ET.fromstring(out).find("logentry")
        if entry is None:
            raise SvnError("the working copy has no history")
        return int(entry.get("revision"))

    if rev == "COMMITTED":
        return str(committed())
    if rev == "PREV":
        return str(max(0, committed() - 1))
    return info("-r", rev)  # a {date}

def split_revs(revs: list[str]) -> tuple[str | None, str | None]:
    """(from, to) of a command line: nothing = BASE vs working copy, one = it vs working copy, two (or A:B / A..B) = between them."""
    if len(revs) == 1:
        for sep in ("..", ":"):
            if sep in revs[0] and not revs[0].startswith("{"):
                a, b = revs[0].split(sep, 1)
                revs = [a, b]
                break
    if len(revs) == 0:
        return "BASE", None
    if len(revs) == 1:
        return revs[0], None
    if len(revs) == 2:
        return revs[0], revs[1]
    raise SvnError("Give at most two revisions (e.g. `altium-visual-diff diff 120 130` or `altium-visual-diff diff BASE`).")


# --------------------------------------------------------------------------- changes

_ITEMS = {"added": "A", "deleted": "D", "modified": "M", "replaced": "M"}


def _relative(raw: str, root: Path, wc_url: str) -> str | None:
    """A path of ``svn diff --summarize`` output relative to the working copy root, with forward slashes."""
    text = raw.strip()
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text):
        base = wc_url.rstrip("/") + "/"
        if not text.startswith(base):
            return None
        return re.sub(r"%([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), text[len(base):])
    path = Path(text)
    if not path.is_absolute():
        path = root / path
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return None


def _base_revisions(root: Path, rels: list[str]) -> dict[str, str]:
    """The revision each file's pristine copy (BASE) has: a working copy can mix revisions after a partial update."""
    result: dict[str, str] = {}
    for start in range(0, len(rels), 40):
        chunk = rels[start : start + 40]
        out = svn("info", "--xml", *chunk, cwd=root).decode("utf-8", "replace")
        for entry in ET.fromstring(out).iter("entry"):
            commit = entry.find("commit")
            rel = _relative(entry.get("path", ""), root, "")
            if rel is not None and commit is not None:
                result[rel] = commit.get("revision") or ""
    return result


def changed_files(revs: list[str], paths: list[str] | None = None, cwd: str | os.PathLike | None = None) -> list[FileChange]:
    """Altium documents (and libraries) changed between the revisions of a diff command line."""
    root = find_wc_root(cwd)
    if root is None:
        raise SvnError("Not inside a Subversion working copy.")
    frm, to = split_revs(revs)
    frm = normalize_rev(frm)
    # Keywords are turned into numbers (PREV/COMMITTED mean nothing for the root folder); BASE stays a keyword because a
    # comparison against the pristine copy is exact even when the working copy mixes revisions.
    from_arg = "BASE" if frm == "BASE" else resolve_rev(root, frm)
    to_number = resolve_rev(root, to) if to is not None else None
    args = ["diff", "--summarize", "--xml", "-r", from_arg if to_number is None else f"{from_arg}:{to_number}"]
    targets = [p for p in (paths or []) if p]
    # `svn diff` wants paths below the working copy; with none given the whole working copy is compared.
    args += [str(Path(p)) for p in targets] if targets else ["."]
    out = svn(*args, cwd=root).decode("utf-8", "replace")
    url = _info(str(root))["url"]
    found: list[tuple[str, str]] = []
    for node in ET.fromstring(out).iter("path"):
        if node.get("kind") != "file":
            continue
        letter = _ITEMS.get(node.get("item", ""))
        rel = _relative(node.text or "", root, url)
        if letter and rel is not None and (candidate_kind(rel) is not None or lib_kind(rel) is not None or text_kind(rel) is not None):
            found.append((letter, rel))

    uuid = wc_uuid(root)
    base = _base_revisions(root, [rel for letter, rel in found if letter != "A"]) if from_arg == "BASE" else {}
    changes: list[FileChange] = []
    for letter, rel in sorted(found, key=lambda f: f[1].lower()):
        old_rev = base.get(rel) if from_arg == "BASE" else from_arg
        old = None if letter == "A" or not old_rev else f"{PREFIX}{uuid}:{old_rev}:{rel}"
        new = None if letter == "D" or to_number is None else f"{PREFIX}{uuid}:{to_number}:{rel}"
        changes.append(FileChange(letter, rel, rel if letter != "A" else None, old, new))
    return changes

def cat(identity_text: str, cwd: str | os.PathLike | None = None) -> bytes:
    """Content of ``svn:<uuid>:<revision>:<path>``."""
    _, rest = identity_text.split(":", 1)
    uuid, revision, path = rest.split(":", 2)
    root = find_wc_root(cwd)
    if root is None:
        raise SvnError("Not inside a Subversion working copy.")
    return svn("cat", "-r", revision, f"{path}@{revision}", cwd=root)


# --------------------------------------------------------------------------- setup helpers


def needs_lock_files(root: str | os.PathLike) -> list[str]:
    """Versioned Altium files that do not carry svn:needs-lock yet."""
    out = svn("propget", "svn:needs-lock", "-R", "--xml", ".", cwd=root, check=False).decode("utf-8", "replace")
    locked: set[str] = set()
    base = Path(root).resolve()
    try:
        for target in ET.fromstring(out).iter("target"):
            rel = _relative(target.get("path", ""), base, "")
            if rel is not None:
                locked.add(rel)
    except ET.ParseError:
        pass
    listing = svn("list", "-R", "--xml", ".", cwd=root).decode("utf-8", "replace")
    result = []
    for entry in ET.fromstring(listing).iter("entry"):
        name = entry.findtext("name") or ""
        if entry.get("kind") == "file" and (candidate_kind(name) or lib_kind(name)) and name not in locked:
            result.append(name)
    return sorted(result)


def detect_vcs(start: str | os.PathLike | None = None) -> str | None:
    """"git" or "svn": whichever manages the nearest enclosing folder (ALTIUM_VCS_TYPE forces one); None when neither does."""
    forced = os.environ.get("ALTIUM_VCS_TYPE", "").strip().lower()
    if forced in ("git", "svn"):
        return forced
    here = Path(start).resolve() if start is not None else Path.cwd()
    for directory in (here, *here.parents):
        if (directory / ".git").exists():
            return "git"
        if (directory / ".svn").is_dir():
            return "svn"
    return None


_AUTO_PROP_PATTERNS = ("*.SchDoc", "*.PcbDoc", "*.SchLib", "*.PcbLib", "*.IntLib", "*.PrjPcb", "*.OutJob", "*.LibPkg", "*.step", "*.stp")


def set_needs_lock(root: str | os.PathLike, files: list[str]) -> None:
    """Sets svn:needs-lock on versioned files (they become read-only until locked; the change still has to be committed)."""
    for start in range(0, len(files), 50):
        svn("propset", "svn:needs-lock", "*", *files[start : start + 50], cwd=root)


def enable_auto_props(config_path: str | os.PathLike | None = None) -> list[str]:
    """
    Makes `svn add` give Altium files svn:needs-lock automatically (user-level client config). Returns the lines it added.
    Binary files are already detected by Subversion itself (svn:mime-type is set from the content).
    """
    path = Path(config_path) if config_path else Path(os.environ.get("APPDATA") or Path.home()) / "Subversion" / "config"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    added: list[str] = []

    def section_range(name: str) -> tuple[int, int] | None:
        start = next((i for i, l in enumerate(lines) if l.strip().lower() == f"[{name}]"), None)
        if start is None:
            return None
        end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
        return start, end

    misc = section_range("miscellany")
    if misc is None:
        lines += ["", "[miscellany]"]
        misc = (len(lines) - 1, len(lines))
    start, end = misc
    flag = next((i for i in range(start + 1, end) if re.match(r"\s*enable-auto-props\s*=", lines[i])), None)
    if flag is None:
        lines.insert(start + 1, "enable-auto-props = yes")
        added.append("enable-auto-props = yes")
    elif not re.search(r"=\s*yes\s*$", lines[flag], re.I):
        lines[flag] = "enable-auto-props = yes"
        added.append("enable-auto-props = yes")

    props = section_range("auto-props")
    if props is None:
        lines += ["", "[auto-props]"]
        props = (len(lines) - 1, len(lines))
    start, end = props
    present = {l.split("=", 1)[0].strip().lower() for l in lines[start + 1 : end] if "=" in l and not l.lstrip().startswith("#")}
    new = [f"{pattern} = svn:needs-lock=*" for pattern in _AUTO_PROP_PATTERNS if pattern.lower() not in present]
    lines[end:end] = new
    added += new
    if added:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return added

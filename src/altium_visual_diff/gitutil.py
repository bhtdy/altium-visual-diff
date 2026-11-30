"""Git and Git LFS helpers."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .altium import candidate_kind
from .libraries import lib_kind
from .textdocs import text_kind

LFS_MAGIC = b"version https://git-lfs.github.com/spec/v1"
ZERO_SHA = re.compile(r"^0+$")


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: str | os.PathLike | None = None, input: bytes | None = None, check: bool = True) -> bytes:
    proc = subprocess.run(["git", *args], cwd=cwd, input=input, capture_output=True)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


@lru_cache(maxsize=64)
def _repo_root(cwd: str) -> Path:
    return Path(git("rev-parse", "--show-toplevel", cwd=cwd).decode().strip())


@lru_cache(maxsize=64)
def _git_dir(cwd: str) -> Path:
    return Path(git("rev-parse", "--absolute-git-dir", cwd=cwd).decode().strip())


# Every git start-up costs 0.1-0.3 s on a machine with endpoint protection, and a repository does not move while a
# process (or the long-lived worker) is running, so these two are resolved once per directory.
def repo_root(cwd: str | os.PathLike | None = None) -> Path:
    return _repo_root(str(Path(cwd).resolve()) if cwd is not None else os.getcwd())


def git_dir(cwd: str | os.PathLike | None = None) -> Path:
    return _git_dir(str(Path(cwd).resolve()) if cwd is not None else os.getcwd())


def is_lfs_pointer(data: bytes) -> bool:
    return data.startswith(LFS_MAGIC) and len(data) < 1024


def _pointer_oid(data: bytes) -> str | None:
    m = re.search(rb"^oid sha256:([0-9a-f]{64})$", data, re.MULTILINE)
    return m.group(1).decode() if m else None


@lru_cache(maxsize=32)
def _lfs_objects_dir(cwd: str) -> Path:
    objects = Path(git("rev-parse", "--git-path", "lfs/objects", cwd=cwd).decode().strip())
    return objects if objects.is_absolute() else Path(cwd) / objects


def resolve_lfs(data: bytes, cwd: str | os.PathLike | None = None) -> bytes:
    """Return real file content for an LFS pointer; pass other data through unchanged."""
    if not is_lfs_pointer(data):
        return data
    oid = _pointer_oid(data)
    if oid:
        try:
            # Keyed by the absolute working directory: the long-lived worker changes directory between requests.
            objects = _lfs_objects_dir(str(Path(cwd).resolve()) if cwd is not None else os.getcwd())
            local = objects / oid[:2] / oid[2:4] / oid
            if local.is_file():
                return local.read_bytes()
        except GitError:
            pass
    # Not in the local store: let git-lfs download (or fail loudly).
    proc = subprocess.run(["git", "lfs", "smudge"], input=data, capture_output=True, cwd=cwd)
    if proc.returncode != 0 or is_lfs_pointer(proc.stdout):
        detail = proc.stderr.decode(errors="replace").strip()
        raise GitError(
            f"LFS object {oid or '?'} is not available locally and could not be fetched"
            + (f": {detail}" if detail else "")
            + ". Try `git lfs fetch` / `git lfs pull`."
        )
    return proc.stdout


@dataclass
class FileChange:
    status: str  # A, D, M, R, C, T
    path: str
    old_path: str | None
    old_sha: str | None
    new_sha: str | None  # None means "read from the working tree"

    @property
    def label(self) -> str:
        if self.old_path and self.old_path != self.path:
            return f"{self.old_path} -> {self.path}"
        return self.path


def _cheap_diff_command(diff_args: list[str]) -> list[str] | None:
    """
    The plumbing command equivalent to a plain `git diff [--cached] [<rev>] [-- paths]`, or None for anything else.

    Porcelain `git diff` against the working tree computes the hash of every modified file, which for an LFS file means
    running the clean filter over a multi-megabyte board each time (over a second). The plumbing commands only compare
    stat data; this tool reads modified files from disk anyway, so it never needs those hashes.
    """
    split = diff_args.index("--") if "--" in diff_args else len(diff_args)
    options, tail = diff_args[:split], diff_args[split:]
    cached = [a for a in options if a in ("--cached", "--staged")]
    others = [a for a in options if a not in ("--cached", "--staged")]
    revs = [a for a in others if not a.startswith("-")]
    if len(revs) != len(others) or len(revs) > 1 or any(".." in r for r in revs):
        return None
    if cached:
        return ["diff-index", "--cached", revs[0] if revs else "HEAD", *tail]
    return ["diff-index", revs[0], *tail] if revs else ["diff-files", *tail]


def changed_files(diff_args: list[str], cwd: str | os.PathLike | None = None) -> list[FileChange]:
    """List changed Altium documents for the given `git diff` arguments."""
    command = _cheap_diff_command(list(diff_args)) or ["diff", *diff_args]
    out = git(command[0], "--raw", "-z", "--no-abbrev", "-M", *command[1:], cwd=cwd)
    fields = out.split(b"\0")
    changes: list[FileChange] = []
    i = 0
    while i < len(fields) and fields[i]:
        meta = fields[i].decode().lstrip(":").split()
        old_sha, new_sha, status = meta[2], meta[3], meta[4]
        letter = status[0]
        if letter in "RC":
            old_path, path = fields[i + 1].decode(), fields[i + 2].decode()
            i += 3
        else:
            old_path, path = None, fields[i + 1].decode()
            i += 2
        if candidate_kind(path) is None and lib_kind(path) is None and text_kind(path) is None:
            continue
        changes.append(
            FileChange(
                letter,
                path,
                old_path or (path if letter != "A" else None),
                None if letter == "A" or ZERO_SHA.match(old_sha) else old_sha,
                None if letter == "D" else (None if ZERO_SHA.match(new_sha) else new_sha),
            )
        )
    return changes


def read_blob(sha: str, cwd: str | os.PathLike | None = None) -> bytes:
    if sha.startswith("svn:"):  # Subversion content identity (see svnutil)
        from . import svnutil

        return svnutil.cat(sha, cwd)
    return resolve_lfs(git("cat-file", "blob", sha, cwd=cwd), cwd=cwd)


def read_worktree(path: str, root: Path) -> bytes:
    return resolve_lfs((root / path).read_bytes(), cwd=root)


def read_sides(change: FileChange, root: Path) -> tuple[bytes | None, bytes | None]:
    old = read_blob(change.old_sha, root) if change.old_sha else None
    if change.status == "D":
        new = None
    elif change.new_sha:
        new = read_blob(change.new_sha, root)
    else:
        new = read_worktree(change.path, root)
    return old, new


def config_set(key: str, value: str, scope: str = "--local", cwd: str | os.PathLike | None = None) -> None:
    git("config", scope, key, value, cwd=cwd)


def config_get(key: str, scope: str = "--local", cwd: str | os.PathLike | None = None) -> str | None:
    out = git("config", scope, "--get", key, cwd=cwd, check=False).decode().strip()
    return out or None

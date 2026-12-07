"""git difftool support.

git starts the tool once per file, one after the other, so a plain tool writes a report and opens a browser tab per file. A session
collects them instead: the first call finds the ``git diff`` that difftool started (its arguments name every file that will be compared),
lists all the Altium files of it in one index that is rewritten as each call goes on, and opens that index once. Each call then marks its
file as being prepared, builds its pages next to the index and marks it done; the call for the last file completes the session.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path

from .report import FileReport, write_session_index, write_xref

STALE_SECONDS = 24 * 3600
_WORD = {"A": "added", "D": "deleted", "M": "modified", "R": "renamed", "C": "copied", "T": "type changed"}


def counters() -> tuple[int, int] | None:
    """(this file's number, number of files) that git passes to a difftool, None when not started by git difftool."""
    try:
        counter, total = int(os.environ["GIT_DIFF_PATH_COUNTER"]), int(os.environ["GIT_DIFF_PATH_TOTAL"])
    except (KeyError, ValueError):
        return None
    return (counter, total) if 1 <= counter <= total else None


# --------------------------------------------------------------------------- finding the `git diff` that started us


def _split(command_line: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(command_line)
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    count = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(command_line, ctypes.byref(count))
    if not argv:
        return command_line.split()
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        ctypes.WinDLL("kernel32").LocalFree(argv)


def _windows_parents() -> dict[int, int]:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    snapshot = k32.CreateToolhelp32Snapshot(2, 0)
    parents: dict[int, int] = {}
    entry = Entry()
    entry.dwSize = ctypes.sizeof(Entry)
    try:
        ok = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            ok = k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snapshot)
    return parents


def _windows_command_line(pid: int) -> str | None:
    """The command line of a process of this user, read from its PEB (64-bit processes only)."""
    import ctypes
    from ctypes import wintypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    nt = ctypes.WinDLL("ntdll")
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k32.ReadProcessMemory.restype = wintypes.BOOL
    nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    nt.NtQueryInformationProcess.restype = ctypes.c_long

    class Basic(ctypes.Structure):
        _fields_ = [("r1", ctypes.c_void_p), ("peb", ctypes.c_void_p), ("r2", ctypes.c_void_p * 2), ("pid", ctypes.c_void_p), ("r3", ctypes.c_void_p)]

    handle = k32.OpenProcess(0x0410, False, pid)  # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
    if not handle:
        return None
    try:
        basic, size = Basic(), wintypes.ULONG()
        if nt.NtQueryInformationProcess(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic), ctypes.byref(size)) != 0 or not basic.peb:
            return None

        def read(address: int, length: int) -> bytes | None:
            buffer, got = ctypes.create_string_buffer(length), ctypes.c_size_t()
            if not k32.ReadProcessMemory(handle, ctypes.c_void_p(address), buffer, length, ctypes.byref(got)):
                return None
            return buffer.raw[: got.value]

        peb = read(basic.peb, 0x30)
        if not peb or len(peb) < 0x28:
            return None
        parameters = int.from_bytes(peb[0x20:0x28], "little")
        text = read(parameters + 0x70, 16)  # RTL_USER_PROCESS_PARAMETERS.CommandLine (a UNICODE_STRING)
        if not text or len(text) < 16:
            return None
        length, buffer_address = int.from_bytes(text[0:2], "little"), int.from_bytes(text[8:16], "little")
        raw = read(buffer_address, length)
        return raw.decode("utf-16-le") if raw else None
    finally:
        k32.CloseHandle(handle)


def _posix_info(pid: int) -> tuple[int, str] | None:
    try:
        parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        args = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return (int(parent), args) if parent and args else None
    except (OSError, ValueError):
        return None


def ancestors(limit: int = 12) -> list[tuple[int, list[str]]]:
    """(pid, argv) of this process's parent, grandparent, ... as far as they can be read."""
    found: list[tuple[int, list[str]]] = []
    pid = os.getpid()
    if os.name == "nt":
        parents = _windows_parents()
        for _ in range(limit):
            pid = parents.get(pid, 0)
            if not pid:
                break
            line = _windows_command_line(pid)
            if line:
                found.append((pid, _split(line)))
    else:
        for _ in range(limit):
            info = _posix_info(pid)
            if info is None:
                break
            pid = info[0]
            if pid <= 1:
                break
            found.append((pid, shlex.split(info[1])))
    return found


def _git_subcommand(argv: list[str]) -> tuple[str, list[str]] | None:
    if not argv or os.path.basename(argv[0]).lower() not in ("git", "git.exe"):
        return None
    i = 1
    while i < len(argv):
        token = argv[i]
        if token in ("-c", "-C"):
            i += 2
        elif token.startswith("-"):
            i += 1
        else:
            return token, argv[i + 1:]
    return None


def parent_diff() -> tuple[int, list[str]] | None:
    """(pid, arguments) of the ``git diff`` that `git difftool` runs; its arguments say which files will be compared."""
    for pid, argv in ancestors():
        sub = _git_subcommand(argv)
        if sub and sub[0] == "diff":
            return pid, sub[1]
    return None


def list_files(diff_args: list[str]) -> list[tuple[str, str]]:
    """(status letter, path) of the files that ``git diff <diff_args>`` compares, paths relative to the repository root."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_EXTERNAL_DIFF", "GIT_DIFF_TOOL", "GIT_DIFF_PATH_COUNTER", "GIT_DIFF_PATH_TOTAL")}
    proc = subprocess.run(["git", "diff", "--name-status", "-z", "--no-ext-diff", *diff_args], capture_output=True, env=env)
    fields = proc.stdout.decode("utf-8", "replace").split("\0")
    files: list[tuple[str, str]] = []
    i = 0
    while i + 1 < len(fields):
        status = fields[i]
        if status[:1] in ("R", "C"):
            files.append((status[0], fields[i + 2] if i + 2 < len(fields) else fields[i + 1]))
            i += 3
        else:
            files.append((status[:1], fields[i + 1]))
            i += 2
    return files


# --------------------------------------------------------------------------- the session


class Session:
    def __init__(self, directory: Path, data: dict):
        self.directory, self.data = directory, data

    @property
    def next_page(self) -> int:
        return int(self.data.get("next_page", 1))

    def _entry(self, path: str) -> dict:
        for entry in self.data["entries"]:
            if entry["path"] == path:
                return entry
        entry = {"path": path, "status": "modified", "state": "pending", "reports": [], "error": ""}
        self.data["entries"].append(entry)
        return entry

    def save(self) -> None:
        self.data["updated"] = time.time()
        pages = [
            FileReport(r["label"], r["status"], page=r["page"], kind=r.get("kind", ""), designators=list(r.get("designators", [])), error=r.get("error") or None)
            for entry in self.data["entries"]
            for r in entry["reports"]
        ]
        write_xref(pages, self.directory)
        _write_atomic(self.directory / "session.json", json.dumps(self.data))
        write_session_index(self.data, self.directory)

    def begin(self, path: str) -> None:
        self._entry(path)["state"] = "working"
        self.save()

    def finish(self, path: str, reports: list[FileReport]) -> None:
        entry = self._entry(path)
        entry["state"] = "done"
        entry["reports"] = [
            {
                "label": r.label, "status": r.status, "page": r.page, "kind": r.kind, "designators": r.designators,
                "identical": r.identical, "error": r.error or "",
                "counts": [sum(c.action == a for c in r.changes) for a in ("added", "removed", "changed")],
                "stats": [r.stats.added, r.stats.removed],
            }
            for r in reports
        ]
        self.data["next_page"] = max([self.next_page] + [int(r.page[5:-5]) + 1 for r in reports if r.page.startswith("file-")])
        self.save()

    def fail(self, path: str, message: str) -> None:
        entry = self._entry(path)
        entry["state"], entry["error"] = "error", message
        self.save()

    def call_done(self, counter: int, total: int) -> None:
        """The call for the last file of git's list completes the session (a listed file git never handed over is dropped)."""
        if counter < total:
            return
        self.data["complete"] = True
        for entry in self.data["entries"]:
            if entry["state"] in ("pending", "working"):
                entry["state"] = "not compared"
        self.save()


def _write_atomic(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def _load(directory: Path) -> dict | None:
    try:
        return json.loads((directory / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def attach(base: Path, make_directory, supported, counter: int, total: int) -> tuple[Session | None, bool]:
    """(session, created) for this difftool call; (None, False) when it cannot be told which files git will compare."""
    info = parent_diff()
    if info is None:
        return None, False
    pid, diff_args = info
    base.mkdir(parents=True, exist_ok=True)
    for old in base.glob(".session-*"):
        try:
            if time.time() - old.stat().st_mtime > STALE_SECONDS:
                old.unlink()
        except OSError:
            pass
    pointer = base / f".session-{pid}"
    if counter > 1 and pointer.exists():
        directory = base / pointer.read_text(encoding="utf-8").strip()
        data = _load(directory)
        if data and data.get("total") == total and time.time() - data.get("updated", 0) < STALE_SECONDS:
            return Session(directory, data), False

    files = [(letter, path) for letter, path in list_files(diff_args) if supported(path)]
    if not files:
        return None, False
    directory = make_directory()
    directory.mkdir(parents=True, exist_ok=True)
    data = {
        "subtitle": "git difftool " + " ".join(diff_args),
        "total": total, "complete": False, "next_page": 1, "created": time.time(), "updated": time.time(),
        "entries": [{"path": path, "status": _WORD.get(letter, "modified"), "state": "pending", "reports": [], "error": ""} for letter, path in files],
    }
    pointer.write_text(directory.name, encoding="utf-8")
    return Session(directory, data), True

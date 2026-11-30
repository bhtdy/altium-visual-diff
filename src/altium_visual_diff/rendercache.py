"""Cache of rendered documents, keyed by content (not by git revision), so a board that appears in several diffs is rendered once.

Two layers: an in-memory LRU (useful in the long-lived worker) and an optional compressed on-disk store. Entries depend on the
document bytes, the coordinate frame (for PCBs) and a fingerprint of the tool and renderer, so upgrades never serve stale output.
"""

from __future__ import annotations

import hashlib
import json
import os
import zlib
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

MAX_DISK_ENTRIES = 40


@lru_cache(maxsize=1)
def renderer_fingerprint() -> str:
    from . import cache

    h = hashlib.sha1(cache.tool_fingerprint().encode())
    try:
        import altium_monkey
        from altium_monkey import altium_pcb_svg_renderer

        h.update(str(getattr(altium_monkey, "__file__", "")).encode())
        stat = os.stat(altium_pcb_svg_renderer.__file__)
        h.update(f"{stat.st_size}:{int(stat.st_mtime)}".encode())
    except Exception:
        pass
    return h.hexdigest()[:16]


def content_id(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class RenderStore:
    def __init__(self, directory: Path | None = None, memory_items: int = 6, doc_items: int = 3):
        self.directory = directory
        self._memory: OrderedDict[str, object] = OrderedDict()
        self._bounds: dict[str, tuple | None] = {}
        self._docs: OrderedDict[str, object] = OrderedDict()
        self.memory_items = memory_items
        self.doc_items = doc_items
        self.hits = self.misses = 0

    @staticmethod
    def open(directory: Path | None) -> "RenderStore | None":
        if os.environ.get("ALTIUM_VCS_NO_CACHE") == "1":
            return None
        return RenderStore(directory)

    # ---------------------------------------------------------------- parsed documents (memory only)

    def doc(self, cid: str):
        doc = self._docs.get(cid)
        if doc is not None:
            self._docs.move_to_end(cid)
        return doc

    def put_doc(self, cid: str, doc) -> None:
        self._docs[cid] = doc
        self._docs.move_to_end(cid)
        while len(self._docs) > self.doc_items:
            self._docs.popitem(last=False)

    # ---------------------------------------------------------------- PCB bounds

    def bounds(self, cid: str):
        """Returns (found, value): value may legitimately be None (the renderer could not compute bounds)."""
        if cid in self._bounds:
            return True, self._bounds[cid]
        path = self._path(f"b-{cid}", ".json")
        if path is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                value = tuple(data) if data else None
                self._bounds[cid] = value
                return True, value
            except (OSError, ValueError):
                pass
        return False, None

    def put_bounds(self, cid: str, value) -> None:
        self._bounds[cid] = value
        path = self._path(f"b-{cid}", ".json")
        if path is not None:
            self._write(path, json.dumps(list(value) if value else None).encode("utf-8"))

    # ---------------------------------------------------------------- rendered documents

    def key(self, kind: str, cid: str, bounds) -> str:
        raw = f"{renderer_fingerprint()}|{kind}|{cid}|{tuple(round(b, 3) for b in bounds) if bounds else None}"
        return hashlib.sha1(raw.encode()).hexdigest()

    def get(self, key: str):
        from .altium import Rendered

        rendered = self._memory.get(key)
        if rendered is not None:
            self._memory.move_to_end(key)
            self.hits += 1
            return rendered
        path = self._path(f"r-{key}", ".z")
        if path is not None:
            try:
                data = json.loads(zlib.decompress(path.read_bytes()))
                rendered = Rendered(data["kind"], data["svg"], data["snapshot"])
                path.touch()
                self._remember(key, rendered)
                self.hits += 1
                return rendered
            except (OSError, ValueError, KeyError, zlib.error):
                pass
        self.misses += 1
        return None

    def put(self, key: str, rendered) -> None:
        self._remember(key, rendered)
        path = self._path(f"r-{key}", ".z")
        if path is not None:
            payload = json.dumps({"kind": rendered.kind, "svg": rendered.svg, "snapshot": rendered.snapshot}).encode("utf-8")
            self._write(path, zlib.compress(payload, 1))
            self._prune()

    def _remember(self, key: str, rendered) -> None:
        self._memory[key] = rendered
        self._memory.move_to_end(key)
        while len(self._memory) > self.memory_items:
            self._memory.popitem(last=False)

    # ---------------------------------------------------------------- disk helpers

    def _path(self, stem: str, suffix: str) -> Path | None:
        return None if self.directory is None else self.directory / (stem + suffix)

    def _write(self, path: Path, data: bytes) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except OSError:
            pass  # a read-only or full disk must never break the diff

    def _prune(self) -> None:
        try:
            entries = sorted(self.directory.glob("r-*.z"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in entries[MAX_DISK_ENTRIES:]:
                old.unlink()
        except OSError:
            pass

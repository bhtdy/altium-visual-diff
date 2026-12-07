"""On-disk cache of rendered report pages.

Rendering a PCB takes many seconds, so the finished page of every (old content, new content) pair is kept and reused. The key
is derived from the document contents (or the git blob ids that identify them), the labels shown on the page and a
fingerprint of this tool, so upgrading the tool or the viewer template never serves stale pages.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict
from functools import lru_cache
from importlib import resources
from pathlib import Path

from .altium import Change
from .report import FileReport
from .svgdiff import SvgDiffStats

MAX_ENTRIES = 200


@lru_cache(maxsize=1)
def tool_fingerprint() -> str:
    h = hashlib.sha1()
    package = resources.files("altium_visual_diff")
    for name in ("altium.py", "libraries.py", "libnormal.py", "textdocs.py", "bomdiff.py", "svgdiff.py", "report.py", "templates/viewer.html", "templates/textdiff.html", "templates/bom.html", "templates/theme.css"):
        try:
            h.update(package.joinpath(name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


def content_id(data: bytes | None) -> str:
    return "-" if data is None else hashlib.sha1(data).hexdigest()


def make_key(label: str, status: str, name: str, old_id: str, new_id: str) -> str:
    raw = "\0".join((tool_fingerprint(), label, status, name, old_id, new_id))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


class ReportCache:
    def __init__(self, root: Path):
        self.root = root

    @staticmethod
    def open(root: Path | None) -> "ReportCache | None":
        if root is None or os.environ.get("ALTIUM_VCS_NO_CACHE") == "1":
            return None
        return ReportCache(root)

    def load(self, key: str) -> tuple[FileReport, str] | None:
        path = self.root / f"{key}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            report = FileReport(
                data["label"],
                data["status"],
                changes=[Change(**c) for c in data["changes"]],
                stats=SvgDiffStats(**data["stats"]),
                summary=data.get("summary", ""),
                kind=data.get("kind", ""),
                designators=list(data.get("designators", [])),
            )
            path.touch()  # most recently used entries survive pruning
            return report, data["page"]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def store(self, key: str, report: FileReport, page: str) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            data = {
                "label": report.label,
                "status": report.status,
                "changes": [asdict(c) for c in report.changes],
                "stats": asdict(report.stats),
                "summary": report.summary,
                "kind": report.kind,
                "designators": report.designators,
                "page": page,
            }
            tmp = self.root / f"{key}.tmp"
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.root / f"{key}.json")
            self._prune()
        except OSError:
            pass  # a read-only or full disk must never break the diff

    def load_parts(self, old_id: str, new_id: str) -> list[tuple[str, str]] | None:
        """The changed components of a library pair found earlier (finding them means normalising every component of both libraries)."""
        try:
            data = json.loads(self._parts_path(old_id, new_id).read_text(encoding="utf-8"))
            return [(name, status) for name, status in data]
        except (OSError, ValueError, TypeError):
            return None

    def store_parts(self, old_id: str, new_id: str, parts: list[tuple[str, str]]) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._parts_path(old_id, new_id).write_text(json.dumps(parts), encoding="utf-8")
        except OSError:
            pass

    def _parts_path(self, old_id: str, new_id: str) -> Path:
        key = hashlib.sha1("\0".join((tool_fingerprint(), "parts", old_id, new_id)).encode()).hexdigest()
        return self.root / f"parts-{key}.json"

    def _prune(self) -> None:
        entries = sorted(self.root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in entries[MAX_ENTRIES:]:
            try:
                old.unlink()
            except OSError:
                pass

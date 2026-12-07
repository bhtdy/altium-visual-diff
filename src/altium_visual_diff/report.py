"""HTML report generation."""

from __future__ import annotations

import html
import json
import os
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from .altium import Change, Rendered, diff_snapshots
from .textdocs import KINDS as TEXT_KINDS, unified_diff
from .svgdiff import SvgDiffStats, diff_svg

MAX_ITEMS_PER_SECTION = 200
_STATUS = {"A": "added", "D": "deleted", "M": "modified", "R": "renamed", "C": "copied", "T": "type changed"}


@dataclass
class FileReport:
    label: str
    status: str
    page: str = ""
    changes: list[Change] = field(default_factory=list)
    stats: SvgDiffStats = field(default_factory=SvgDiffStats)
    error: str | None = None
    summary: str = ""  # one line about what a comparison without drawing covers (parts, sheets, ...)
    kind: str = ""  # "schematic" or "pcb" for a drawn board or sheet (what the cross-reference links)
    designators: list[str] = field(default_factory=list)  # the components of such a document (both sides)

    @property
    def identical(self) -> bool:
        return not self.error and not self.changes and not (self.stats.added or self.stats.removed)


def compose_file_report(label: str, status: str, old: Rendered | None, new: Rendered | None) -> tuple[FileReport, str]:
    """Diff two renderings and return the report plus the finished viewer page (not yet written anywhere)."""
    report = FileReport(label, _STATUS.get(status, status))
    report.changes = diff_snapshots(old.snapshot if old else None, new.snapshot if new else None)
    shown = new or old
    if shown is not None and shown.kind in ("schematic", "pcb"):
        report.kind = shown.kind
        names = {re.sub(r"#\d+$", "", key) for side in (old, new) if side is not None for key in side.snapshot.get("components", {})}
        report.designators = sorted(names)
    if (new or old) is not None and (new or old).kind in TEXT_KINDS:
        return report, _render_text_viewer(report, old.text if old else (), new.text if new else ())
    svg, report.stats = diff_svg(old.svg if old else None, new.svg if new else None)
    return report, _render_viewer(report, svg)


def write_file_report(report: FileReport, page: str, index: int, out_dir: Path) -> FileReport:
    report.page = f"file-{index}.html"
    (out_dir / report.page).write_text(page, encoding="utf-8")
    return report


def build_file_report(
    label: str, status: str, old: Rendered | None, new: Rendered | None, index: int, out_dir: Path
) -> FileReport:
    report, page = compose_file_report(label, status, old, new)
    return write_file_report(report, page, index, out_dir)


REINSTALL_HINT = (
    "The tool's installation looks incomplete or damaged (a library is missing). In Altium use Updates and Versions in the Git menu and "
    "install the current version again, or run Install-AltiumVcs.ps1."
)


def explain_error(error: str) -> str:
    """The error text, with what to do about it when it points at a broken installation rather than at the document."""
    if "No module named" in error or "cannot import name" in error:
        return f"{error}. {REINSTALL_HINT}"
    return error


def build_error_report(label: str, status: str, error: str, index: int, out_dir: Path) -> FileReport:
    error = explain_error(error)
    report = FileReport(label, _STATUS.get(status, status), page=f"file-{index}.html", error=error)
    body = f"<p style='color:#b71c1c;font:14px sans-serif;padding:16px'>Could not render <b>{html.escape(label)}</b>: {html.escape(error)}</p>"
    (out_dir / report.page).write_text(f"<!DOCTYPE html><meta charset='utf-8'>{body}<p><a href='index.html'>back</a></p>", encoding="utf-8")
    return report


def _prepare_svg(svg: str) -> str:
    svg = re.sub(r"^<\?xml[^>]*\?>\s*", "", svg)

    def patch(match: re.Match) -> str:
        tag = match.group(0)
        tag = re.sub(r"\s(width|height|id)\s*=\s*\"[^\"]*\"", "", tag)
        return tag.replace("<svg", '<svg id="drawing" preserveAspectRatio="xMidYMid meet"', 1)

    return re.sub(r"<svg\b[^>]*>", patch, svg, count=1)


def _changes_html(changes: list[Change]) -> str:
    if not changes:
        return "<h2>Object changes</h2><p class='more'>No object-level differences detected.</p>"
    out = ["<h2>Object changes</h2>"]
    sections: dict[str, list[Change]] = {}
    for c in changes:
        sections.setdefault(c.section, []).append(c)
    sign = {"added": "+", "removed": "&minus;", "changed": "~"}
    for section, items in sections.items():
        out.append(f"<h2>{html.escape(section)} ({len(items)})</h2><ul>")
        for c in items[:MAX_ITEMS_PER_SECTION]:
            out.append(f"<li data-section='{html.escape(section, quote=True)}' data-key='{html.escape(c.key, quote=True)}'><span class='badge {c.action}'>{sign[c.action]}</span>{html.escape(c.label)}")
            for d in c.details:
                out.append(f"<div class='detail'>{html.escape(d)}</div>")
            out.append("</li>")
        if len(items) > MAX_ITEMS_PER_SECTION:
            out.append(f"<li class='more'>&hellip; and {len(items) - MAX_ITEMS_PER_SECTION} more</li>")
        out.append("</ul>")
    return "".join(out)


THEME_BOOT = (
    "(function(){var t=new URLSearchParams(location.search).get('theme')||window.ALTIUM_VCS_THEME||'auto';"
    "if(t==='auto')t=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';"
    "document.documentElement.dataset.theme=t;})();"
)


def _theme_css() -> str:
    return resources.files("altium_visual_diff").joinpath("templates/theme.css").read_text(encoding="utf-8")


def _render_viewer(report: FileReport, svg: str) -> str:
    template = resources.files("altium_visual_diff").joinpath("templates/viewer.html").read_text(encoding="utf-8")
    meta = (
        f"{html.escape(report.status)} &middot; "
        f"<b class='add'>+{report.stats.added}</b> <b class='rem'>&minus;{report.stats.removed}</b> drawing elements"
    )
    return (
        template.replace("__TITLE__", html.escape(report.label))
        .replace("__KIND__", html.escape(report.kind))
        .replace("__META__", meta)
        .replace("__THEME_BOOT__", THEME_BOOT)
        .replace("__THEME_CSS__", _theme_css())
        .replace("__CHANGES__", _changes_html(report.changes))
        .replace("__SVG__", _prepare_svg(svg))
    )


def _text_diff_html(old: tuple[str, ...], new: tuple[str, ...]) -> str:
    lines = unified_diff(old, new)
    if not lines:
        return "<p class='more'>The text is identical.</p>"
    rows = []
    for marker, text in lines:
        css = {"+": "tadd", "-": "trem", "@": "thunk"}.get(marker, "tctx")
        shown = text if marker == "@" else f"{marker} {text}"
        rows.append(f"<div class='{css}'>{html.escape(shown) or '&nbsp;'}</div>")
    return "".join(rows)


def _render_text_viewer(report: FileReport, old: tuple[str, ...], new: tuple[str, ...]) -> str:
    template = resources.files("altium_visual_diff").joinpath("templates/textdiff.html").read_text(encoding="utf-8")
    counts = {a: sum(c.action == a for c in report.changes) for a in ("added", "removed", "changed")}
    meta = (
        f"{html.escape(report.status)} &middot; <b class='add'>+{counts['added']}</b> <b class='rem'>&minus;{counts['removed']}</b> "
        f"<b class='chg'>~{counts['changed']}</b> items"
        + (f" &middot; {html.escape(report.summary)}" if report.summary else "")
    )
    return (
        template.replace("__TITLE__", html.escape(report.label))
        .replace("__META__", meta)
        .replace("__THEME_BOOT__", THEME_BOOT)
        .replace("__THEME_CSS__", _theme_css())
        .replace("__CHANGES__", _changes_html(report.changes))
        .replace("__TEXT__", _text_diff_html(old, new))
    )


def compose_text_report(label: str, status: str, changes: list[Change], old: tuple[str, ...], new: tuple[str, ...], summary: str = "") -> tuple[FileReport, str]:
    """A page for a comparison that has no drawing: the change list next to a unified text diff (see bomdiff)."""
    report = FileReport(label, _STATUS.get(status, status), changes=changes, summary=summary)
    return report, _render_text_viewer(report, old, new)


def _segments_html(segments: list[tuple[str, str]]) -> str:
    out = []
    for text, kind in segments:
        shown = html.escape(text)
        out.append({"old": f"<del>{shown}</del>", "new": f"<ins>{shown}</ins>", "arrow": f"<span class='arrow'>{shown}</span>"}.get(kind, shown))
    return "".join(out)


def _bom_table_html(rows: list) -> str:
    from .bomdiff import COLUMNS, group

    if not rows:
        return "<p class='none'>Neither side has any components.</p>"
    head = "".join(f"<th>{html.escape(name)}</th>" for _, name in COLUMNS)

    def table(shown: list, css: str) -> str:
        body = []
        for row in shown:
            cells = "".join(f"<td class='{key}'>{_segments_html(row.cells[key])}</td>" for key, _ in COLUMNS)
            body.append(f"<tr class='{row.status}'>{cells}</tr>")
        return f"<table class='{css}'><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"

    return table(group(rows), "grouped") + table(rows, "single")


def compose_bom_report(label: str, status: str, rows: list, changes: list[Change], summary: str = "") -> tuple[FileReport, str]:
    """The redline page of a BOM comparison: a row per component or per group of identical ones, old values struck through in red before the new ones."""
    report = FileReport(label, _STATUS.get(status, status), changes=changes, summary=summary)
    counts = {a: sum(r.status == a for r in rows) for a in ("added", "removed", "changed")}
    meta = (
        f"{html.escape(report.status)} &middot; <b class='add'>+{counts['added']}</b> <b class='rem'>&minus;{counts['removed']}</b> "
        f"<b class='chg'>~{counts['changed']}</b> components" + (f" &middot; {html.escape(summary)}" if summary else "")
    )
    template = resources.files("altium_visual_diff").joinpath("templates/bom.html").read_text(encoding="utf-8")
    page = (
        template.replace("__TITLE__", html.escape(label))
        .replace("__META__", meta)
        .replace("__THEME_BOOT__", THEME_BOOT)
        .replace("__THEME_CSS__", _theme_css())
        .replace("__TABLE__", _bom_table_html(rows))
    )
    return report, page


def write_xref(reports: list[FileReport], out_dir: Path) -> None:
    """xref.js: the schematics and boards of this run and their designators, so a page can send a click to the other kind of document.

    It is a file of its own (like theme.js) because the pages themselves are cached and reused by other runs."""
    pages = [
        {"page": r.page, "kind": r.kind, "label": r.label, "designators": r.designators}
        for r in reports
        if r.kind and r.page and not r.error
    ]
    (out_dir / "xref.js").write_text("window.ALTIUM_XREF = " + json.dumps(pages) + ";\n", encoding="utf-8")


def _summary_html(error: str, identical: bool, counts: tuple[int, int, int], drawing: tuple[int, int]) -> str:
    if error:
        return f"<span style='color:#b71c1c'>{html.escape(error)}</span>"
    if identical:
        return "no differences"
    added, removed, changed = counts
    return (
        f"objects: <b style='color:#2e7d32'>+{added}</b> <b style='color:#c62828'>&minus;{removed}</b> "
        f"<b style='color:#ef6c00'>~{changed}</b>"
        + (f" &middot; drawing: +{drawing[0]} &minus;{drawing[1]}" if drawing[0] or drawing[1] else "")
    )


_INDEX_STYLE = (
    "body{font:14px 'Segoe UI',sans-serif;margin:24px;color:var(--text);background:var(--bg)}table{border-collapse:collapse}"
    "td,th{padding:6px 14px;border-bottom:1px solid var(--row-line);text-align:left}th{color:var(--muted)}a{color:var(--body-link)}"
)


def write_session_index(data: dict, out_dir: Path) -> Path:
    """The live index of a git difftool session: every file git will compare, with the pages of those already done.

    Files still to do show as waiting (the file being prepared as such); while the session is not complete the page reloads itself."""
    entries = data["entries"]
    finished = sum(e["state"] in ("done", "error", "not compared") for e in entries)
    rows = []
    for e in entries:
        path = html.escape(e["path"])
        status = html.escape(e["status"])
        if e["state"] == "pending":
            rows.append(f"<tr class='wait'><td>{path}</td><td>{status}</td><td class='state'>waiting</td></tr>")
        elif e["state"] == "working":
            rows.append(f"<tr class='work'><td>{path}</td><td>{status}</td><td class='state'><span class='spin'></span>preparing the diff&hellip;</td></tr>")
        elif e["state"] == "error":
            rows.append(f"<tr><td>{path}</td><td>{status}</td><td><span style='color:#b71c1c'>{html.escape(e['error'])}</span></td></tr>")
        elif e["state"] == "not compared":
            rows.append(f"<tr class='wait'><td>{path}</td><td>{status}</td><td class='state'>not compared</td></tr>")
        elif not e["reports"]:
            rows.append(f"<tr><td>{path}</td><td>{status}</td><td>no differences</td></tr>")
        else:
            for r in e["reports"]:
                summary = _summary_html(r["error"], r["identical"], tuple(r["counts"]), tuple(r["stats"]))
                rows.append(f"<tr><td><a href='{html.escape(r['page'])}'>{html.escape(r['label'])}</a></td><td>{html.escape(r['status'])}</td><td>{summary}</td></tr>")
    complete = bool(data.get("complete"))
    progress = (
        f"{len(entries)} file{'s' if len(entries) != 1 else ''} compared"
        if complete
        else f"Preparing the diffs: <b>{finished}</b> of <b>{len(entries)}</b> done. This page updates by itself."
    )
    reload_script = (
        ""
        if complete
        else (
            "<script>(function(){var updated=%d;if(Date.now()-updated>15*60*1000){document.getElementById('note').textContent="
            "'This list stopped updating (the difftool was interrupted?).';return;}setTimeout(function(){location.reload();},1500);})();</script>"
        )
        % int(data.get("updated", 0) * 1000)
    )
    body = (
        "<!DOCTYPE html><meta charset='utf-8'><title>Altium diff</title>"
        f"<script src='theme.js'></script><script>{THEME_BOOT}</script>"
        f"<style>{_theme_css()}{_INDEX_STYLE}"
        ".wait td{color:var(--muted)}.work td{font-weight:600}.state{white-space:nowrap}"
        ".spin{display:inline-block;width:10px;height:10px;margin-right:8px;border:2px solid #ef6c00;border-right-color:transparent;border-radius:50%;animation:s .9s linear infinite}"
        "@keyframes s{to{transform:rotate(360deg)}}</style>"
        f"<h1>Altium diff</h1><p>{html.escape(data.get('subtitle', ''))}</p><p>{progress}</p><p id='note' style='color:#b71c1c'></p>"
        "<table><tr><th>File</th><th>Status</th><th>Summary</th></tr>" + "".join(rows) + "</table>" + reload_script
    )
    path = out_dir / "index.html"
    temp = out_dir / "index.html.tmp"
    temp.write_text(body, encoding="utf-8")
    os.replace(temp, path)
    return path


def write_index(reports: list[FileReport], out_dir: Path, subtitle: str) -> Path:
    write_xref(reports, out_dir)
    rows = []
    for r in reports:
        counts = tuple(sum(c.action == a for c in r.changes) for a in ("added", "removed", "changed"))
        summary = _summary_html(r.error or "", r.identical, counts, (r.stats.added, r.stats.removed))
        rows.append(
            f"<tr><td><a href='{r.page}'>{html.escape(r.label)}</a></td><td>{html.escape(r.status)}</td><td>{summary}</td></tr>"
        )
    body = (
        "<!DOCTYPE html><meta charset='utf-8'><title>Altium visual diff</title>"
        f"<script src='theme.js'></script><script>{THEME_BOOT}</script>"
        f"<style>{_theme_css()}"
        "body{font:14px 'Segoe UI',sans-serif;margin:24px;color:var(--text);background:var(--bg)}table{border-collapse:collapse}"
        "td,th{padding:6px 14px;border-bottom:1px solid var(--row-line);text-align:left}th{color:var(--muted)}a{color:var(--body-link)}</style>"
        f"<h1>Altium diff</h1><p>{html.escape(subtitle)}</p>"
        "<table><tr><th>File</th><th>Status</th><th>Summary</th></tr>" + "".join(rows) + "</table>"
        if rows
        else "<!DOCTYPE html><meta charset='utf-8'><p>No Altium documents changed.</p>"
    )
    path = out_dir / "index.html"
    path.write_text(body, encoding="utf-8")
    return path

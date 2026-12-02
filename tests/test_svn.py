import os
import shutil
import subprocess
from pathlib import Path

import pytest

from altium_visual_diff import cli, svnutil
from altium_visual_diff.gitutil import read_sides

from helpers import make_pcb, make_pcblib, make_sch


def _tool(name: str) -> str | None:
    try:
        exe = Path(svnutil.svn_exe())
    except svnutil.SvnError:
        return None
    sibling = exe.with_name(name + ".exe")
    return str(sibling) if sibling.is_file() else shutil.which(name)


pytestmark = pytest.mark.skipif(_tool("svnadmin") is None, reason="Subversion command line tools not installed")


def run(*args, cwd=None):
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


@pytest.fixture
def wc(tmp_path, monkeypatch):
    """A working copy with two commits: r1 adds board/sheet/library, r2 changes board and sheet."""
    svnutil.svn_exe.cache_clear()
    svnutil._info.cache_clear()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("ALTIUM_VCS_NO_OPEN", "1")
    run(_tool("svnadmin"), "create", str(tmp_path / "repo"))
    root = tmp_path / "wc"
    run(svnutil.svn_exe(), "checkout", (tmp_path / "repo").as_uri(), str(root))
    make_pcb(root / "board.PcbDoc", variant=1)
    make_sch(root / "sheet.SchDoc", variant=1)
    base = make_pcblib(root / "parts.PcbLib")
    run(svnutil.svn_exe(), "add", "board.PcbDoc", "sheet.SchDoc", "parts.PcbLib", cwd=root)
    run(svnutil.svn_exe(), "commit", "-m", "r1", cwd=root)
    make_pcb(root / "board.PcbDoc", variant=2)
    make_sch(root / "sheet.SchDoc", variant=2)
    run(svnutil.svn_exe(), "commit", "-m", "r2", cwd=root)
    run(svnutil.svn_exe(), "update", cwd=root)
    monkeypatch.chdir(root)
    return root


def paths(changes):
    return {(c.status, c.path) for c in changes}


def test_the_nearest_enclosing_folder_decides_which_vcs_is_used(wc, tmp_path, monkeypatch):
    assert svnutil.detect_vcs() == "svn"
    assert svnutil.find_wc_root() == wc.resolve()
    (wc / "sub").mkdir()
    assert svnutil.detect_vcs(wc / "sub") == "svn"
    assert svnutil.detect_vcs(tmp_path) is None
    monkeypatch.setenv("ALTIUM_VCS_TYPE", "git")
    assert svnutil.detect_vcs() == "git"


def test_revision_forms(wc):
    both = {("M", "board.PcbDoc"), ("M", "sheet.SchDoc")}
    assert paths(svnutil.changed_files([])) == set()                       # nothing changed since BASE
    assert paths(svnutil.changed_files(["1"])) == both                     # r1 against the working copy
    assert paths(svnutil.changed_files(["r1", "r2"])) == both
    assert paths(svnutil.changed_files(["1:2"])) == both
    assert paths(svnutil.changed_files(["PREV", "COMMITTED"])) == both
    assert paths(svnutil.changed_files(["0", "1"])) == {("A", "board.PcbDoc"), ("A", "sheet.SchDoc"), ("A", "parts.PcbLib")}
    assert paths(svnutil.changed_files(["1", "2"], ["sheet.SchDoc"])) == {("M", "sheet.SchDoc")}
    with pytest.raises(svnutil.SvnError):
        svnutil.changed_files(["1", "2", "3"])


def test_local_changes_are_compared_with_the_pristine_copy_and_contents_come_from_svn(wc):
    make_pcb(wc / "board.PcbDoc", variant=1)
    (change,) = svnutil.changed_files([])
    assert (change.status, change.path) == ("M", "board.PcbDoc") and change.new_sha is None
    old, new = read_sides(change, wc)
    assert old != new and new == (wc / "board.PcbDoc").read_bytes()
    assert svnutil.cat(svnutil.PREFIX + f"{svnutil.wc_uuid(wc)}:2:board.PcbDoc", wc) == old   # BASE is r2 after the update


def test_deleted_and_moved_documents(wc):
    run(svnutil.svn_exe(), "move", "sheet.SchDoc", "renamed.SchDoc", cwd=wc)
    run(svnutil.svn_exe(), "commit", "-m", "r3", cwd=wc)
    run(svnutil.svn_exe(), "delete", "parts.PcbLib", cwd=wc)
    run(svnutil.svn_exe(), "commit", "-m", "r4", cwd=wc)
    assert paths(svnutil.changed_files(["2", "3"])) == {("D", "sheet.SchDoc"), ("A", "renamed.SchDoc")}
    assert paths(svnutil.changed_files(["3", "4"])) == {("D", "parts.PcbLib")}

    args = cli.build_parser().parse_args(["diff", "2", "3"])
    args.paths = []
    changes = cli._svn_changes(args, wc.resolve())
    assert [(c.status, c.path, c.old_path) for c in changes] == [("R", "renamed.SchDoc", "sheet.SchDoc")]


def test_visual_report_and_text_diff(wc, capsys):
    out = wc.parent / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out), "1", "2"]) == 0
    index = (out / "index.html").read_text(encoding="utf-8")
    assert "board.PcbDoc" in index and "sheet.SchDoc" in index and "parts.PcbLib" not in index
    assert "gad-add" in (out / "file-1.html").read_text(encoding="utf-8")

    capsys.readouterr()
    assert cli.main(["textdiff", "1", "2", "--", "sheet.SchDoc"]) == 0
    text = capsys.readouterr().out
    assert "+  SIG_B @ (2000, 2000)" in text and "--- a/sheet.SchDoc" in text


def test_library_components_are_diffed_one_by_one(wc, tmp_path):
    base = wc.parent / "base.PcbLib"
    shutil.copy(wc / "parts.PcbLib", base)
    make_pcblib(wc / "parts.PcbLib", extend_from=base)
    run(svnutil.svn_exe(), "commit", "-m", "lib", cwd=wc)
    out = wc.parent / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out), "2", "3", "--", "parts.PcbLib"]) == 0
    index = (out / "index.html").read_text(encoding="utf-8")
    assert "C0402" in index and "R0603" in index and "SOT23" not in index


def test_cached_pages_are_reused(wc, capfd):
    out = wc.parent / "report"
    cli.main(["diff", "--no-open", "--out", str(out), "1", "2"])
    capfd.readouterr()
    cli.main(["diff", "--no-open", "--out", str(out), "1", "2"])
    assert "cached" in capfd.readouterr().err


def test_svn_init_sets_needs_lock_and_client_config(wc, tmp_path):
    assert cli.main(["svn-init"]) == 0
    assert run(svnutil.svn_exe(), "propget", "svn:needs-lock", "board.PcbDoc", cwd=wc).strip() == "*"
    assert svnutil.needs_lock_files(wc) == []

    config = tmp_path / "config"
    config.write_text("[miscellany]\n# enable-auto-props = yes\n\n[auto-props]\n*.txt = svn:eol-style=native\n", encoding="utf-8")
    added = svnutil.enable_auto_props(config)
    text = config.read_text(encoding="utf-8")
    assert "enable-auto-props = yes" in added and "*.SchDoc = svn:needs-lock=*" in text and "*.txt = svn:eol-style=native" in text
    assert svnutil.enable_auto_props(config) == []                           # idempotent
    assert text.count("*.PcbDoc") == 1


def test_bom_diff_compares_the_projects_bom_between_revisions_and_against_the_pristine_copy(wc, tmp_path):
    (wc / "board.PrjPcb").write_bytes(b"[Design]\r\nVersion=1.0\r\n\r\n[Document1]\r\nDocumentPath=sheet.SchDoc\r\n\r\n")
    run(svnutil.svn_exe(), "add", "board.PrjPcb", cwd=wc)
    run(svnutil.svn_exe(), "commit", "-m", "project", cwd=wc)
    run(svnutil.svn_exe(), "update", cwd=wc)

    out = tmp_path / "between"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "1", "3", "--", "board.PrjPcb"]) == 0
    # r1 had no project file at all: the whole BOM is new
    page = (out / "file-1.html").read_text(encoding="utf-8")
    assert "added" in page and "C1" in page and "R1" in page

    make_sch(wc / "sheet.SchDoc", variant=1)   # drops C1 in the working copy (R1 only)
    local = tmp_path / "local"
    assert cli.main(["bom-diff", "--no-open", "--out", str(local), "--", "board.PrjPcb"]) == 0
    page = (local / "file-1.html").read_text(encoding="utf-8")
    assert "Components (1)" in page and "C1" in page and "2 -&gt; 1 parts" in page
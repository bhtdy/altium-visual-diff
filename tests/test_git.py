import subprocess
import sys
from pathlib import Path

import pytest

from git_altium import cli
from git_altium.gitutil import changed_files, is_lfs_pointer, read_sides, repo_root

from helpers import make_pcb, make_sch


def run(*args, cwd, check=True):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=check, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    pytest.importorskip("altium_monkey")
    if run("git", "lfs", "version", cwd=tmp_path, check=False).returncode != 0:
        pytest.skip("git-lfs not installed")
    root = tmp_path / "repo"
    root.mkdir()
    run("git", "init", "-q", cwd=root)
    run("git", "config", "user.email", "t@example.com", cwd=root)
    run("git", "config", "user.name", "Test", cwd=root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("GIT_PREFIX", raising=False)
    assert cli.main(["init"]) == 0
    make_pcb(root / "board.PcbDoc", variant=1)
    make_sch(root / "sheet.SchDoc", variant=1)
    run("git", "add", ".", cwd=root)
    run("git", "commit", "-qm", "v1", cwd=root)
    make_pcb(root / "board.PcbDoc", variant=2)
    make_sch(root / "sheet.SchDoc", variant=2)
    return root


def test_init_routes_files_through_lfs_with_altium_diff_driver(repo):
    attrs = (repo / ".gitattributes").read_text()
    assert "*.PcbDoc filter=lfs diff=altium merge=lfs -text" in attrs
    blob = run("git", "cat-file", "blob", "HEAD:board.PcbDoc", cwd=repo).stdout
    assert is_lfs_pointer(blob.encode())
    # re-running is idempotent
    assert cli.main(["init"]) == 0
    assert (repo / ".gitattributes").read_text() == attrs


def test_changes_are_read_through_lfs(repo):
    changes = {c.path: c for c in changed_files(["HEAD"], cwd=repo)}
    assert set(changes) == {"board.PcbDoc", "sheet.SchDoc"}
    old, new = read_sides(changes["board.PcbDoc"], repo_root(repo))
    assert not is_lfs_pointer(old) and not is_lfs_pointer(new)
    assert old != new


def test_git_diff_uses_textconv_summary(repo):
    run("git", "add", ".", cwd=repo)
    out = run("git", "diff", "--cached", cwd=repo).stdout
    assert "C1" in out and "+" in out
    assert "version https://git-lfs" not in out


def test_visual_report_is_generated(repo, capsys):
    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "HEAD"]) == 0
    index = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "board.PcbDoc" in index and "sheet.SchDoc" in index
    viewer = (out_dir / "file-1.html").read_text(encoding="utf-8")
    assert 'id="drawing"' in viewer and "gad-add" in viewer


def test_report_for_staged_and_committed_ranges(repo):
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v2", cwd=repo)
    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "HEAD~1", "HEAD", "--", "sheet.SchDoc"]) == 0
    assert (out_dir / "file-1.html").exists() and not (out_dir / "file-2.html").exists()
    assert "sheet.SchDoc" in (out_dir / "file-1.html").read_text(encoding="utf-8")


def test_legacy_sch_extension_is_diffed_and_foreign_sch_is_skipped(repo):
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v2", cwd=repo)
    make_sch(repo / "legacy.Sch", variant=1)
    (repo / "foreign.sch").write_text("<eagle/>")
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "legacy", cwd=repo)
    make_sch(repo / "legacy.Sch", variant=2)
    (repo / "foreign.sch").write_text("<eagle version='2'/>")
    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "HEAD", "--", "legacy.Sch", "foreign.sch"]) == 0
    viewer = (out_dir / "file-1.html").read_text(encoding="utf-8")
    assert "legacy.Sch" in viewer and "gad-add" in viewer
    assert ">foreign.sch<" not in (out_dir / "index.html").read_text(encoding="utf-8")


def test_no_browser_when_nothing_visibly_changed(repo, monkeypatch, capsys):
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v2", cwd=repo)
    before = (repo / "sheet.SchDoc").read_bytes()
    make_sch(repo / "sheet.SchDoc", variant=2)  # regenerated unique ids: different bytes, same design
    assert (repo / "sheet.SchDoc").read_bytes() != before
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.delenv("GIT_ALTIUM_NO_OPEN", raising=False)
    assert cli.main(["diff", "--out", str(repo / "report"), "HEAD"]) == 0
    assert not opened
    assert "no visual or object differences" in capsys.readouterr().out


def _index_rows(out_dir):
    import re

    html = (out_dir / "index.html").read_text(encoding="utf-8")
    rows = re.findall(r"<tr><td><a[^>]*>([^<]*)</a></td><td>([^<]*)</td>", html)
    return [(status, label.replace("&gt;", ">")) for label, status in rows]


def test_rename_of_untracked_working_tree_file_is_paired(repo):
    (repo / "board.PcbDoc").rename(repo / "main board.PcbDoc")  # not staged: git diff sees only a deletion
    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "HEAD"]) == 0
    rows = dict((label, status) for status, label in _index_rows(out_dir))
    assert rows["board.PcbDoc -> main board.PcbDoc"] == "renamed"
    assert len(rows) == 2  # the rename and the modified sheet, no stray "deleted"/"added" entries


def test_rename_across_commits_is_paired_even_when_pathspec_names_only_new_file(repo):
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v2", cwd=repo)
    run("git", "rm", "-q", "board.PcbDoc", cwd=repo)
    run("git", "commit", "-qm", "delete", cwd=repo)
    make_pcb(repo / "renamed.PcbDoc", variant=2)
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "add under new name", cwd=repo)
    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "HEAD~3", "HEAD", "--", "renamed.PcbDoc"]) == 0
    assert _index_rows(out_dir) == [("renamed", "board.PcbDoc -> renamed.PcbDoc")]


def test_unrelated_delete_and_add_are_not_paired(repo):
    from altium_monkey import AltiumPcbDoc

    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v2", cwd=repo)
    run("git", "rm", "-q", "board.PcbDoc", cwd=repo)
    other = AltiumPcbDoc()
    other.set_outline_rectangle_mils(0, 0, 900, 900)
    other.add_net("A")
    other.add_net("B")
    other.add_component(designator="U9", footprint="QFN32", position_mils=(300, 300))
    other.add_component(designator="J3", footprint="HDR2", position_mils=(600, 300))
    other.save(str(repo / "other.PcbDoc"))
    run("git", "add", ".", cwd=repo)
    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "--cached"]) == 0
    assert sorted(_index_rows(out_dir)) == [("added", "other.PcbDoc"), ("deleted", "board.PcbDoc")]


def test_cheap_diff_command_only_for_worktree_forms():
    from git_altium.gitutil import _cheap_diff_command as c

    assert c([]) == ['diff-files']
    assert c(['HEAD', '--', 'a']) == ['diff-index', 'HEAD', '--', 'a']
    assert c(['--cached']) == ['diff-index', '--cached', 'HEAD']
    assert c(['A', 'B']) is None and c(['A..B']) is None and c(['-w']) is None



def test_libraries_get_the_diff_driver_and_are_diffed_per_component(repo):
    from helpers import make_pcblib

    assert "*.PcbLib filter=lfs diff=altium merge=lfs -text" in (repo / ".gitattributes").read_text()
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v2", cwd=repo)
    base = make_pcblib(repo / "parts.PcbLib")
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "lib", cwd=repo)
    make_pcblib(repo / "parts.PcbLib", extend_from=base)

    text = run("git", "diff", "HEAD", "--", "parts.PcbLib", cwd=repo).stdout
    assert "version https://git-lfs" not in text and "C0402" in text

    out_dir = repo / "report"
    assert cli.main(["diff", "--no-open", "--out", str(out_dir), "HEAD"]) == 0
    index = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "parts.PcbLib" in index and "C0402" in index and "R0603" in index and "SOT23" not in index

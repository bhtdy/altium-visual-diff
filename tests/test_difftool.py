import json
import subprocess
from pathlib import Path

import pytest

from altium_visual_diff import cli, difftool


def run(*args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True, encoding="utf-8")


PRJ = "[Design]\r\nVersion=1.0\r\n\r\n[Document1]\r\nDocumentPath={}\r\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    run("git", "init", "-q", cwd=root)
    run("git", "config", "user.email", "t@example.com", cwd=root)
    run("git", "config", "user.name", "Test", cwd=root)
    (root / "a.PrjPcb").write_bytes(PRJ.format("A.SchDoc").encode())
    (root / "b.OutJob").write_bytes(b"[Output1]\r\nName=one\r\n")
    (root / "notes.txt").write_text("v1")
    run("git", "add", ".", cwd=root)
    run("git", "commit", "-qm", "v1", cwd=root)
    (root / "a.PrjPcb").write_bytes(PRJ.format("B.SchDoc").encode())
    (root / "b.OutJob").write_bytes(b"[Output1]\r\nName=two\r\n")
    (root / "notes.txt").write_text("v2")
    monkeypatch.chdir(root)
    monkeypatch.delenv("GIT_PREFIX", raising=False)
    monkeypatch.setenv("ALTIUM_VCS_NO_OPEN", "1")
    monkeypatch.setattr(cli, "_default_out", lambda name: tmp_path / "out" / name)
    return root


def call(repo, tmp_path, path, counter, total, monkeypatch):
    """One run of the difftool for ``path`` the way git does it: old and new content as files, plus the counters."""
    old = tmp_path / f"old-{counter}"
    old.write_bytes(subprocess.run(["git", "show", f"HEAD:{path}"], cwd=repo, capture_output=True).stdout)
    monkeypatch.setenv("GIT_DIFF_PATH_COUNTER", str(counter))
    monkeypatch.setenv("GIT_DIFF_PATH_TOTAL", str(total))
    return cli.main(["difftool", str(old), str(repo / path), path, "--no-open"])


def test_the_files_git_will_compare_come_from_the_arguments_of_the_git_diff_it_runs(repo):
    files = difftool.list_files(["HEAD"])
    assert files == [("M", "a.PrjPcb"), ("M", "b.OutJob"), ("M", "notes.txt")]
    assert difftool.list_files(["HEAD", "--", "b.OutJob"]) == [("M", "b.OutJob")]
    run("git", "mv", "b.OutJob", "c.OutJob", cwd=repo)
    assert ("R", "c.OutJob") in difftool.list_files(["HEAD"])


def test_the_git_diff_of_a_difftool_is_recognised_among_the_processes_above_us():
    assert difftool._git_subcommand(["C:\\Git\\cmd\\git.exe", "-c", "a=b", "diff", "HEAD~1", "--", "x"]) == ("diff", ["HEAD~1", "--", "x"])
    assert difftool._git_subcommand(["git", "difftool", "-t", "altium"])[0] == "difftool"
    assert difftool._git_subcommand(["python.exe", "diff"]) is None


def test_calls_of_one_difftool_run_share_one_index_that_lists_every_file_from_the_start(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(difftool, "parent_diff", lambda: (4242, ["HEAD"]))
    sessions = tmp_path / "out" / "altium-difftool"

    assert call(repo, tmp_path, "a.PrjPcb", 1, 3, monkeypatch) == 0
    (folder,) = [p for p in sessions.iterdir() if p.is_dir()]
    index = (folder / "index.html").read_text(encoding="utf-8")
    assert "a.PrjPcb" in index and "b.OutJob" in index           # the second file is listed before it was compared
    assert "href='file-1.html'" in index and "waiting" in index and "notes.txt" not in index   # not an Altium file
    assert "location.reload" in index and "1</b> of <b>2" in index

    assert call(repo, tmp_path, "b.OutJob", 2, 3, monkeypatch) == 0
    assert call(repo, tmp_path, "notes.txt", 3, 3, monkeypatch) == 0   # git hands over every changed file, Altium or not
    assert [p for p in sessions.iterdir() if p.is_dir()] == [folder]   # no folder per call
    index = (folder / "index.html").read_text(encoding="utf-8")
    assert "2 files compared" in index and "location.reload" not in index and "waiting" not in index
    assert (folder / "file-1.html").exists() and (folder / "file-2.html").exists()
    state = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    assert state["complete"] and [e["state"] for e in state["entries"]] == ["done", "done"]


def test_without_the_git_diff_above_it_each_file_gets_a_report_of_its_own(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(difftool, "parent_diff", lambda: None)
    assert call(repo, tmp_path, "a.PrjPcb", 1, 3, monkeypatch) == 0
    assert (tmp_path / "out" / "altium-difftool" / "a.PrjPcb" / "file-1.html").exists()


def test_clean_deletes_the_reports_and_only_with_cache_the_caches(repo, capsys):
    git = Path(run("git", "rev-parse", "--absolute-git-dir", cwd=repo).stdout.strip())
    for name in ("altium-diff", "altium-difftool", "altium-diff-cache", "altium-render-cache"):
        (git / name / "run-1").mkdir(parents=True)
        (git / name / "run-1" / "file-1.html").write_text("x" * 1000)
    (git / "config").read_text()   # git's own files are never touched

    assert cli.main(["clean"]) == 0
    out = capsys.readouterr().out
    assert "Deleted 2 diff report folders" in out and "caches" not in out
    assert not (git / "altium-diff").exists() and not (git / "altium-difftool").exists()
    assert (git / "altium-diff-cache" / "run-1").exists() and (git / "altium-render-cache").exists()

    assert cli.main(["clean", "--cache"]) == 0
    out = capsys.readouterr().out
    assert "no diff reports" in out and "Deleted the caches" in out
    assert not (git / "altium-diff-cache").exists() and not (git / "altium-render-cache").exists()
    assert (git / "config").exists() and (git / "HEAD").exists()

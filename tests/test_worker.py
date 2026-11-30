import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from altium_visual_diff import altium
from altium_visual_diff.rendercache import RenderStore, content_id

from helpers import make_pcb, make_sch


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True, encoding="utf-8")


def test_render_store_reuses_renders_and_bounds_by_content(tmp_path):
    pcb1 = make_pcb(tmp_path / "a.PcbDoc", variant=1).read_bytes()
    pcb2 = make_pcb(tmp_path / "b.PcbDoc", variant=2).read_bytes()
    store = RenderStore(tmp_path / "cache")

    first = altium.render_pair(pcb1, pcb2, "board.PcbDoc", store)
    assert store.misses == 2 and store.hits == 0

    # same pair again: both sides come from memory, nothing is parsed
    second = altium.render_pair(pcb1, pcb2, "board.PcbDoc", store)
    assert store.hits == 2
    assert second[0].svg == first[0].svg and second[1].snapshot == first[1].snapshot

    # a new process (fresh memory) finds them on disk
    fresh = RenderStore(tmp_path / "cache")
    third = altium.render_pair(pcb1, pcb2, "board.PcbDoc", fresh)
    assert fresh.hits == 2 and fresh.misses == 0
    assert third[1].svg == first[1].svg

    # B appears again as the "old" side of the next diff: B is reused, only C is rendered
    pcb3 = make_pcb(tmp_path / "c.PcbDoc", variant=1).read_bytes() + b""
    assert content_id(pcb3) == content_id(pcb1)  # same content as A -> reused as well
    altium.render_pair(pcb2, pcb3, "board.PcbDoc", fresh)
    assert fresh.misses == 0


def test_render_store_matches_uncached_output(tmp_path):
    sch1 = make_sch(tmp_path / "a.SchDoc", variant=1).read_bytes()
    sch2 = make_sch(tmp_path / "b.SchDoc", variant=2).read_bytes()
    plain = altium.render_pair(sch1, sch2, "s.SchDoc")
    cached = altium.render_pair(sch1, sch2, "s.SchDoc", RenderStore(tmp_path / "cache"))
    assert plain[0].svg == cached[0].svg and plain[1].svg == cached[1].svg


@pytest.fixture
def worker(tmp_path):
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "appdata"), PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "altium_visual_diff", "serve", "--idle-minutes", "5", "--parent-pid", str(os.getpid())],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
    )
    info = json.loads(proc.stdout.readline())
    base = f"http://127.0.0.1:{info['port']}"

    def call(path, body=None, token=info["token"]):
        request = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers={"X-Token": token, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read())

    yield call, tmp_path / "appdata" / "AltiumVcs" / "worker.json", proc
    proc.kill()
    proc.wait()


def test_worker_runs_diffs_in_a_warm_process_and_rejects_bad_tokens(tmp_path, worker):
    call, state_file, proc = worker
    pid = json.loads(state_file.read_text())["pid"]  # the venv launcher's own pid differs from the interpreter's
    assert call("/ping")["pid"] == pid

    with pytest.raises(urllib.error.HTTPError) as denied:
        call("/ping", token="wrong")
    assert denied.value.code == 403

    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "T", cwd=repo)
    make_pcb(repo / "board.PcbDoc", variant=1)
    _git("add", ".", cwd=repo)
    _git("commit", "-qm", "v1", cwd=repo)
    make_pcb(repo / "board.PcbDoc", variant=2)

    request = {"cwd": str(repo), "argv": ["diff", "--no-open", "HEAD", "--"], "env": {"ALTIUM_VCS_NO_OPEN": "1", "ALTIUM_VCS_THEME": "dark", "NOT_ALLOWED": "x"}}
    first = call("/run", request)
    assert first["exit"] == 0
    report = next(line.split(":", 1)[1].strip() for line in first["stdout"].splitlines() if line.startswith("Report:"))
    assert Path(report).is_file()
    assert "dark" in (Path(report).parent / "theme.js").read_text()

    second = call("/run", request)
    assert second["exit"] == 0 and "cached" in second["stderr"]

    # argparse errors come back as a result instead of killing the worker
    bad = call("/run", {"cwd": str(repo), "argv": ["no-such-command"]})
    assert bad["exit"] != 0
    assert call("/ping")["pid"] == pid

    call("/shutdown", {})
    proc.wait(timeout=20)
    assert not state_file.exists()

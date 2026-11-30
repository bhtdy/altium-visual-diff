from pathlib import Path

import pytest

from altium_visual_diff import cli, libraries
from altium_visual_diff.altium import diff_snapshots

from helpers import make_pcblib, make_schlib


def read(path: Path) -> bytes:
    return path.read_bytes()


@pytest.fixture
def pcblibs(tmp_path):
    old = make_pcblib(tmp_path / "old.PcbLib")
    return read(old), read(make_pcblib(tmp_path / "new.PcbLib", extend_from=old))


@pytest.fixture
def schlibs(tmp_path):
    old = make_schlib(tmp_path / "old.SchLib")
    return read(old), read(make_schlib(tmp_path / "new.SchLib", extend_from=old))


def test_changed_parts_are_found_per_component(pcblibs, schlibs):
    assert libraries.changed_parts(*pcblibs) == [("C0402", "A"), ("R0603", "M")]
    assert libraries.changed_parts(*schlibs) == [("LED", "A"), ("RES", "M")]
    assert libraries.changed_parts(schlibs[0], None) == [("CAP", "D"), ("RES", "D")]
    assert libraries.changed_parts(schlibs[1], schlibs[1]) == []


def test_footprint_pair_is_drawn_in_one_frame_with_pad_changes(pcblibs):
    old, new = libraries.render_part_pair(*pcblibs, "lib.PcbLib", "R0603")
    assert old.svg and new.svg
    changes = diff_snapshots(old.snapshot, new.snapshot)
    assert any(c.section == "pads" and c.action == "changed" for c in changes)
    old, new = libraries.render_part_pair(*pcblibs, "lib.PcbLib", "C0402")
    assert old is None and new is not None


def test_symbol_pair_has_pin_changes(schlibs):
    old, new = libraries.render_part_pair(*schlibs, "lib.SchLib", "RES")
    changes = diff_snapshots(old.snapshot, new.snapshot)
    assert [c.label for c in changes if c.section == "pins" and c.action == "added"] == ["pin 3 C"]


def test_unparsable_library_falls_back_to_text(pcblibs, monkeypatch):
    def refuse(*args, **kwargs):
        raise ValueError("cannot parse")

    monkeypatch.setattr(libraries, "_open_library", refuse)
    old, new = libraries.render_part_pair(*pcblibs, "lib.PcbLib", "R0603")
    changes = diff_snapshots(old.snapshot, new.snapshot)
    assert changes and all("drawing unavailable" in c.section for c in changes)


def test_library_text_lists_every_component(pcblibs):
    text = libraries.library_text(pcblibs[0], "old.PcbLib")
    assert "@@@@ R0603.txt" in text and "@@@@ SOT23.txt" in text and "_layout" not in text


def test_diff_writes_one_page_per_changed_component(pcblibs, tmp_path, monkeypatch):
    monkeypatch.setenv("ALTIUM_VCS_NO_OPEN", "1")
    old, new = tmp_path / "a.PcbLib", tmp_path / "b.PcbLib"
    old.write_bytes(pcblibs[0])
    new.write_bytes(pcblibs[1])
    out = tmp_path / "out"
    assert cli.main(["compare", "--no-open", str(old), str(new), "--out", str(out)]) == 0
    index = (out / "index.html").read_text(encoding="utf-8")
    assert "R0603" in index and "C0402" in index and "SOT23" not in index

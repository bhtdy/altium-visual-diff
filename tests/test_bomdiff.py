import subprocess
from pathlib import Path

import pytest

from altium_visual_diff import bomdiff, cli

from helpers import make_sch

PROJECT = "[Design]\r\nVersion=1.0\r\n\r\n{documents}"


def project(*sheets):
    docs = "".join(f"[Document{i}]\r\nDocumentPath={s}\r\n\r\n" for i, s in enumerate(sheets, 1))
    return (PROJECT.format(documents=docs)).encode()


def run(*args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    pytest.importorskip("altium_monkey")
    root = tmp_path / "repo"
    (root / "hw").mkdir(parents=True)
    run("git", "init", "-q", cwd=root)
    run("git", "config", "user.email", "t@example.com", cwd=root)
    run("git", "config", "user.name", "Test", cwd=root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("GIT_PREFIX", raising=False)
    monkeypatch.setenv("ALTIUM_VCS_NO_OPEN", "1")
    make_sch(root / "hw" / "main.SchDoc", variant=1)                 # R1
    (root / "hw" / "board.PrjPcb").write_bytes(project("main.SchDoc"))
    run("git", "add", ".", cwd=root)
    run("git", "commit", "-qm", "v1", cwd=root)
    make_sch(root / "hw" / "main.SchDoc", variant=2)                 # R1 + C1
    run("git", "commit", "-qam", "v2", cwd=root)
    return root


def bom_of(root, rev):
    side = bomdiff.Side("git", root, rev)
    return bomdiff.build_bom(bomdiff.gather(side, "hw/board.PrjPcb"))


def test_a_projects_bom_is_built_from_the_sheets_it_lists_at_a_revision(repo):
    old, new = bom_of(repo, "HEAD~1"), bom_of(repo, "HEAD")
    assert sorted(old.components) == ["R1"] and sorted(new.components) == ["C1", "R1"]
    assert old.sheets == new.sheets == 1
    # the synthetic parts share one comment (=Value) and no footprint, so they form one BOM line
    (line,) = new.lines.values()
    assert line["props"]["quantity"] == "2" and line["props"]["designators"] == "C1, R1"
    assert "param Designator" not in line["props"]


def test_added_parts_change_the_line_and_are_listed_as_components(repo):
    changes = bomdiff.compare(bom_of(repo, "HEAD~1"), bom_of(repo, "HEAD"))
    (line,) = [c for c in changes if c.section == "BOM lines"]
    assert line.action == "changed" and line.details == ["quantity: 1 -> 2", "designators added: C1"]
    assert [(c.section, c.action, c.key) for c in changes if c.section == "Components"] == [("Components", "added", "C1")]


def test_a_comment_that_names_a_parameter_shows_that_parameters_value(repo, monkeypatch):
    parts = [
        {"designator": "R1", "kind": "STANDARD", "library reference": "RES", "footprint": "0603", "description": "", "params": {"Comment": "=Value", "Value": "10k"}},
        {"designator": "R2", "kind": "STANDARD", "library reference": "RES", "footprint": "0603", "description": "", "params": {"Comment": "=Value", "Value": "22k"}},
        {"designator": "R3", "kind": "STANDARD", "library reference": "RES", "footprint": "0603", "description": "", "params": {"Comment": "=Missing"}},
    ]
    monkeypatch.setattr(bomdiff, "_parse", lambda data, name: parts)
    bom = bom_of(repo, "HEAD")
    assert sorted(line["label"].split("  ")[0] for line in bom.lines.values()) == ["10k", "22k", "=Missing"]

def test_quantity_and_designator_changes_of_a_line_say_which_designators(repo):
    a = bomdiff.Bom()
    b = bomdiff.Bom()
    for bom, designators in ((a, ["R1", "R2", "R10"]), (b, ["R1", "R3", "R10", "R11"])):
        for d in designators:
            bom.components[d] = {"comment": "10k", "library reference": "RES", "footprint": "0603", "description": ""}
        bom.lines["10k\x000603\x00"] = {"label": "10k  [0603]", "props": {"quantity": str(len(designators)), "designators": ", ".join(designators)}, "designators": designators}
    (line,) = [c for c in bomdiff.compare(a, b) if c.section == "BOM lines"]
    assert line.action == "changed"
    assert line.details == ["quantity: 3 -> 4", "designators added: R3, R11", "designators removed: R2"]


def test_bom_text_lines_are_sorted_naturally_and_name_the_designators():
    bom = bomdiff.Bom()
    bom.lines["a"] = {"label": "R", "props": {"quantity": "2", "designators": "R2, R10"}, "designators": ["R2", "R10"]}
    assert bomdiff.text_of(bom) == ("   2 x R   ::   R2, R10",)
    assert sorted(["R10", "R2", "R1"], key=bomdiff.natural) == ["R1", "R2", "R10"]


def test_graphical_and_no_bom_components_are_not_part_of_the_bom(repo, monkeypatch):
    parsed = [
        {"designator": "R1", "kind": "STANDARD", "library reference": "RES", "footprint": "", "description": "", "params": {}},
        {"designator": "X1", "kind": "GRAPHICAL", "library reference": "LOGO", "footprint": "", "description": "", "params": {}},
        {"designator": "TP1", "kind": "STANDARD_NO_BOM", "library reference": "TP", "footprint": "", "description": "", "params": {}},
    ]
    monkeypatch.setattr(bomdiff, "_parse", lambda data, name: parsed)
    bom = bom_of(repo, "HEAD")
    assert list(bom.components) == ["R1"] and bom.skipped == 2


def test_sheets_leaving_the_working_copy_and_missing_ones_are_reported_not_fatal(repo):
    (repo / "hw" / "board.PrjPcb").write_bytes(project("main.SchDoc", "gone.SchDoc", "..\\..\\elsewhere.SchDoc"))
    bom = bom_of(repo, None)
    assert sorted(bom.components) == ["C1", "R1"]
    assert set(bom.missing) == {"hw/gone.SchDoc", "../elsewhere.SchDoc"}


def test_the_command_writes_a_page_per_project_and_opens_nothing_for_identical_boms(repo, tmp_path, capsys):
    out = tmp_path / "out"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "HEAD~1", "HEAD", "--", "hw"]) == 0
    page = (out / "file-1.html").read_text(encoding="utf-8")
    assert "hw/board.PrjPcb (BOM)" in (out / "index.html").read_text(encoding="utf-8")
    assert "BOM lines (1)" in page and "Components (1)" in page and "C1" in page
    assert "1 -&gt; 2 parts" in page and 'id="drawing"' not in page

    # nothing changed between a revision and itself
    out2 = tmp_path / "out2"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out2), "HEAD", "HEAD", "--", "hw/board.PrjPcb"]) == 0
    assert "no differences" in capsys.readouterr().out


def test_working_tree_changes_and_deleted_projects(repo, tmp_path):
    make_sch(repo / "hw" / "main.SchDoc", variant=1)   # back to R1 only, uncommitted
    out = tmp_path / "wt"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "--", "hw/board.PrjPcb"]) == 0
    assert "Components (1)" in (out / "file-1.html").read_text(encoding="utf-8")

    (repo / "hw" / "board.PrjPcb").unlink()
    out = tmp_path / "gone"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "HEAD", "--", "hw"]) == 0
    assert "deleted" in (out / "file-1.html").read_text(encoding="utf-8")


def test_a_second_run_is_served_from_the_cache(repo, tmp_path, capsys):
    for name in ("one", "two"):
        assert cli.main(["bom-diff", "--no-open", "--out", str(tmp_path / name), "HEAD~1", "HEAD", "--", "hw"]) == 0
    assert "cached" in capsys.readouterr().err


def test_bomdoc_supplier_choices_are_compared_and_volatile_stock_is_ignored():
    def bomdoc(supplier, stock):
        lines = [
            "|RECORD=CatalogItem|UNIQUEID=ABC|DESIGNITEMID=R1|DESCRIPTION=Resistor",
            f"|RECORD=PartChoice|MANUFACTURER=Yageo|MANUFACTURERPARTNO=RC0603|SUPPLIER={supplier}|SUPPLIERPARTNO=123|AVAILABLEQUANTITY={stock}",
        ]
        return "\r\n".join(lines).encode()

    def inputs(data):
        return bomdiff.Inputs(b"", {}, [], {"hw/main.BomDoc": data})

    same = bomdiff.bomdoc_changes(inputs(bomdoc("Digi-Key", 10)), inputs(bomdoc("Digi-Key", 99)))
    assert same == []
    changes = bomdiff.bomdoc_changes(inputs(bomdoc("Digi-Key", 10)), inputs(bomdoc("Mouser", 10)))
    assert changes and all(c.section.startswith("main.BomDoc: ") for c in changes)
    assert [(c.action, c.key) for c in changes] == [("removed", "ABC › Digi-Key 123"), ("added", "ABC › Mouser 123")]

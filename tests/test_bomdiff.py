import subprocess
from pathlib import Path

import pytest

from altium_visual_diff import bomdiff, cli

from helpers import make_sch

PROJECT = "[Design]\r\nVersion=1.0\r\n\r\n{documents}"


def project(*sheets, parameters=None):
    docs = "".join(f"[Document{i}]\r\nDocumentPath={s}\r\n\r\n" for i, s in enumerate(sheets, 1))
    docs += "".join(f"[Parameter{i}]\r\nName={k}\r\nValue={v}\r\n\r\n" for i, (k, v) in enumerate((parameters or {}).items(), 1))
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


def part(designator, kind="STANDARD", libref="RES", **params):
    return {"designator": designator, "kind": kind, "library reference": libref, "footprint": "", "description": "", "params": params}


def bom_of(root, rev):
    side = bomdiff.Side("git", root, rev)
    return bomdiff.build_bom(bomdiff.gather(side, "hw/board.PrjPcb"))


def bom_from(monkeypatch, parts, boms=None, project_bytes=b"[Design]\r\n"):
    monkeypatch.setattr(bomdiff, "_parse", lambda data, name: parts)
    return bomdiff.build_bom(bomdiff.Inputs(project_bytes, {"main.SchDoc": b"x"}, [], boms or {}))


def text_of(segments):
    return "".join(t for t, _ in segments)


def test_a_projects_bom_is_built_from_the_sheets_it_lists_at_a_revision(repo):
    old, new = bom_of(repo, "HEAD~1"), bom_of(repo, "HEAD")
    assert sorted(old.components) == ["R1"] and sorted(new.components) == ["C1", "R1"]
    assert old.sheets == new.sheets == 1
    # the synthetic parts share one comment (=Value) and no footprint, so they form one BOM line
    (line,) = new.lines.values()
    assert line["quantity"] == "2" and line["designators"] == ["C1", "R1"]


def test_legacy_sch_sheets_are_read_too():
    assert bomdiff.sheets_of(project("PMU Aux.Sch", "x.PcbDoc", "..\\up\\other.SchDoc"), "a/p.PrjPcb")[0] == ["a/PMU Aux.Sch", "up/other.SchDoc"]


def test_added_parts_show_in_the_designator_cell_and_the_quantity(repo):
    (row,) = [r for r in bomdiff.compare(bom_of(repo, "HEAD~1"), bom_of(repo, "HEAD")) if r.status != "same"]
    assert row.status == "changed"
    assert row.cells["quantity"] == [("1", "old"), (" \u2192 ", "arrow"), ("2", "new")]
    assert row.cells["designators"] == [("C1", "new"), (", R1", "")]
    assert row.details == ["Quantity: 1 -> 2", "designators added: C1"]


def test_a_changed_manufacturer_part_number_is_the_old_one_struck_out_then_an_arrow_then_the_new_one(monkeypatch):
    old = bom_from(monkeypatch, [part("R1", **{"Item Number": "A-1", "Manufacturer Part Number 1": "OLD-1"})])
    new = bom_from(monkeypatch, [part("R1", **{"Item Number": "A-1", "Manufacturer Part Number 1": "NEW-2"})])
    (row,) = bomdiff.compare(old, new)
    assert row.cells["mpn"] == [("OLD-1", "old"), (" \u2192 ", "arrow"), ("NEW-2", "new")]
    assert row.cells["item"] == [("A-1", "")] and row.status == "changed"


def test_designators_are_listed_as_ranges_with_removed_ones_struck_and_added_ones_marked():
    old = [f"D{n}" for n in (1, 2, 3, 4, 5, 6, 8, 12)]
    new = [f"D{n}" for n in (7, 8, 12, 14, 15)]
    segments = bomdiff._designators(old, new)
    assert segments == [("D1-D6", "old"), (", ", ""), ("D7", "new"), (", D8, D12, ", ""), ("D14-D15", "new")]
    assert text_of(segments) == "D1-D6, D7, D8, D12, D14-D15"


def test_an_unchanged_line_is_not_a_change_and_a_new_or_dropped_line_is_a_whole_row(monkeypatch):
    a = bom_from(monkeypatch, [part("R1", Comment="10k"), part("C1", libref="CAP", Comment="1u")])
    b = bom_from(monkeypatch, [part("R1", Comment="10k"), part("L1", libref="IND", Comment="2u")])
    rows = {r.cells["name"][0][0]: r for r in bomdiff.compare(a, b)}
    assert rows["10k"].status == "same"
    assert rows["1u"].status == "removed" and rows["1u"].cells["designators"] == [("C1", "old")]
    assert rows["2u"].status == "added" and rows["2u"].cells["quantity"] == [("1", "new")]
    assert [c.action for c in bomdiff.changes_of(list(rows.values()))] == ["removed", "added"]


def test_lines_are_paired_by_item_number_when_the_name_changes(monkeypatch):
    a = bom_from(monkeypatch, [part("R1", **{"Item Number": "A-1", "Comment": "10k"})])
    b = bom_from(monkeypatch, [part("R1", **{"Item Number": "A-1", "Comment": "10K 1%"})])
    (row,) = bomdiff.compare(a, b)
    assert row.status == "changed" and row.cells["name"] == [("10k", "old"), (" \u2192 ", "arrow"), ("10K 1%", "new")]


def test_formulas_and_comments_show_the_parameters_they_name_including_the_projects(monkeypatch):
    parameters = project(parameters={"ProjASMNum": "ASM-001613", "ProjASMRev": "01"})
    bom = bom_from(monkeypatch, [
        part("ASM1", **{"Item Number": "=ProjASMNum+'-01-'+ProjASMRev", "Comment": "=Value", "Value": "10k"}),
        part("R3", Comment="=Missing"),
    ], project_bytes=parameters)
    assert sorted((l["item"], l["name"]) for l in bom.lines.values()) == [("", "=Missing"), ("ASM-001613-01-01", "10k")]


def test_the_manufacturer_comes_from_the_part_choice_with_the_suppliers_part_number(monkeypatch):
    bomdoc = "\r\n".join([
        "|RECORD=CatalogItem|UNIQUEID=lib\\RES|DESIGNITEMID=RES",
        "|RECORD=PartChoice|MANUFACTURER=Yageo|MANUFACTURERPARTNO=RC-A|SUPPLIER=DigiKey|SUPPLIERPARTNO=111-ND",
        "|RECORD=PartChoice|MANUFACTURER=Other|MANUFACTURERPARTNO=RC-B|SUPPLIER=Mouser|SUPPLIERPARTNO=222",
        "|RECORD=CatalogItem|UNIQUEID=lib\\CON|DESIGNITEMID=CON",
        "|RECORD=PartChoice|MANUFACTURER=TE|MANUFACTURERPARTNO=5-1|SUPPLIER=Arrow|SUPPLIERPARTNO=5-1",
        "|RECORD=PartChoice|MANUFACTURER=TE|MANUFACTURERPARTNO=5-1|SUPPLIER=Mouser|SUPPLIERPARTNO=571-5-1",
    ]).encode()
    bom = bom_from(
        monkeypatch,
        [part("R1", **{"Supplier 1": "Mouser", "Supplier Part Number 1": "222"}), part("J1", libref="CON", **{"Supplier 1": "Newark", "Supplier Part Number 1": "99X"})],
        {"hw/main.BomDoc": bomdoc},
    )
    assert bom.components["R1"]["manufacturer"] == "Other" and bom.components["R1"]["mpn"] == "RC-B"
    # a supplier the BOM document does not list: every choice names the same manufacturer part, so it is known anyway
    assert bom.components["J1"]["mpn"] == "5-1" and bom.components["J1"]["supplier"] == "Newark"


def test_digi_key_and_digikey_are_one_supplier(monkeypatch):
    a = bom_from(monkeypatch, [part("R1", **{"Supplier 1": "Digi-Key"})])
    b = bom_from(monkeypatch, [part("R1", **{"Supplier 1": "DigiKey"})])
    assert [r.status for r in bomdiff.compare(a, b)] == ["same"]


def test_graphical_and_no_bom_components_are_not_part_of_the_bom_but_mechanical_ones_are(monkeypatch):
    bom = bom_from(monkeypatch, [
        part("R1"), part("X1", "GRAPHICAL", "LOGO"), part("TP1", "STANDARD_NO_BOM", "TP"), part("BT2", "MECHANICAL", "BATTERY"),
    ])
    assert sorted(bom.components) == ["BT2", "R1"] and bom.skipped == 2


def test_sheets_leaving_the_working_copy_and_missing_ones_are_reported_not_fatal(repo):
    (repo / "hw" / "board.PrjPcb").write_bytes(project("main.SchDoc", "gone.SchDoc", "..\\..\\elsewhere.SchDoc"))
    bom = bom_of(repo, None)
    assert sorted(bom.components) == ["C1", "R1"]
    assert set(bom.missing) == {"hw/gone.SchDoc", "../elsewhere.SchDoc"}


def test_the_command_writes_a_redline_table_per_project_and_opens_nothing_for_identical_boms(repo, tmp_path, capsys):
    out = tmp_path / "out"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "HEAD~1", "HEAD", "--", "hw"]) == 0
    page = (out / "file-1.html").read_text(encoding="utf-8")
    assert "hw/board.PrjPcb (BOM)" in (out / "index.html").read_text(encoding="utf-8")
    assert "<th>Manufacturer Part Number</th>" in page and "<del>1</del>" in page and "<ins>2</ins>" in page and "<ins>C1</ins>" in page
    assert "1 -&gt; 2 parts" in page

    # nothing changed between a revision and itself
    out2 = tmp_path / "out2"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out2), "HEAD", "HEAD", "--", "hw/board.PrjPcb"]) == 0
    assert "no differences" in capsys.readouterr().out


def test_working_tree_changes_and_deleted_projects(repo, tmp_path):
    make_sch(repo / "hw" / "main.SchDoc", variant=1)   # back to R1 only, uncommitted
    out = tmp_path / "wt"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "--", "hw/board.PrjPcb"]) == 0
    assert "<del>C1</del>" in (out / "file-1.html").read_text(encoding="utf-8")

    (repo / "hw" / "board.PrjPcb").unlink()
    out = tmp_path / "gone"
    assert cli.main(["bom-diff", "--no-open", "--out", str(out), "HEAD", "--", "hw"]) == 0
    assert "deleted" in (out / "file-1.html").read_text(encoding="utf-8")


def test_a_second_run_is_served_from_the_cache(repo, tmp_path, capsys):
    for name in ("one", "two"):
        assert cli.main(["bom-diff", "--no-open", "--out", str(tmp_path / name), "HEAD~1", "HEAD", "--", "hw"]) == 0
    assert "cached" in capsys.readouterr().err

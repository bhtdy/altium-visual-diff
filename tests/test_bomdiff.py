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


def test_legacy_sch_sheets_are_read_too():
    assert bomdiff.sheets_of(project("PMU Aux.Sch", "x.PcbDoc", "..\\up\\other.SchDoc"), "a/p.PrjPcb")[0] == ["a/PMU Aux.Sch", "up/other.SchDoc"]


def test_an_added_part_is_a_whole_new_row_keyed_by_designator(repo):
    rows = {r.cells["designator"][0][0]: r for r in bomdiff.compare(bom_of(repo, "HEAD~1"), bom_of(repo, "HEAD"))}
    assert rows["R1"].status == "same" and rows["C1"].status == "added"
    assert rows["C1"].cells["designator"] == [("C1", "new")]
    assert [c.action for c in bomdiff.changes_of(list(rows.values()))] == ["added"]


def test_a_swapped_part_is_one_row_with_every_changed_value_struck_out_then_an_arrow_then_the_new_one(monkeypatch):
    old = bom_from(monkeypatch, [part("A1", **{"Item Number": "A-1", "Comment": "OLD", "Manufacturer Part Number 1": "OLD-1"})])
    new = bom_from(monkeypatch, [part("A1", **{"Item Number": "A-2", "Comment": "NEW", "Manufacturer Part Number 1": "NEW-2"})])
    (row,) = bomdiff.compare(old, new)
    assert row.status == "changed" and row.cells["designator"] == [("A1", "")]
    assert row.cells["mpn"] == [("OLD-1", "old"), (" \u2192 ", "arrow"), ("NEW-2", "new")]
    assert row.cells["item"] == [("A-1", "old"), (" \u2192 ", "arrow"), ("A-2", "new")]
    assert row.details == ["Item Number: A-1 -> A-2", "Name: OLD -> NEW", "Manufacturer Part Number: OLD-1 -> NEW-2"]
    assert len(bomdiff.changes_of([row])) == 1


def test_unchanged_parts_are_not_changes_and_dropped_ones_are_struck_out_whole(monkeypatch):
    a = bom_from(monkeypatch, [part("R1", Comment="10k"), part("C1", libref="CAP", Comment="1u")])
    b = bom_from(monkeypatch, [part("R1", Comment="10k"), part("L1", libref="IND", Comment="2u")])
    rows = {r.cells["designator"][0][0]: r for r in bomdiff.compare(a, b)}
    assert rows["R1"].status == "same"
    assert rows["C1"].status == "removed" and rows["C1"].cells["name"] == [("1u", "old")]
    assert rows["L1"].status == "added" and rows["L1"].cells["name"] == [("2u", "new")]
    assert [r.cells["designator"][0][0] for r in bomdiff.compare(a, b)] == ["C1", "L1", "R1"]


def test_components_that_look_the_same_and_changed_the_same_way_share_one_row_of_designator_ranges(monkeypatch):
    def parts(mpn, numbers):
        return [part(f"R{n}", **{"Item Number": "A-1", "Comment": "4K7", "Manufacturer Part Number 1": mpn}) for n in numbers]

    old = bom_from(monkeypatch, parts("OLD", [1, 2, 3, 5, 10]) + parts("KEEP", [20, 21]))
    new = bom_from(monkeypatch, parts("NEW", [1, 2, 3, 5, 10]) + parts("KEEP", [20, 21]))
    grouped = bomdiff.group(bomdiff.compare(old, new))
    swapped, kept = grouped
    assert swapped.status == "changed" and swapped.cells["designator"] == [("R1-R3, R5, R10", "")] and swapped.cells["quantity"] == [("5", "")]
    assert swapped.cells["mpn"] == [("OLD", "old"), (" \u2192 ", "arrow"), ("NEW", "new")]
    assert kept.status == "same" and kept.cells["designator"] == [("R20-R21", "")]
    # the change list names the group once, not each designator
    (change,) = bomdiff.changes_of(bomdiff.compare(old, new))
    assert change.label.startswith("R1-R3, R5, R10")


def test_grouped_added_parts_are_green_and_a_different_change_is_a_different_row(monkeypatch):
    old = bom_from(monkeypatch, [part("R1", Comment="a")])
    new = bom_from(monkeypatch, [part("R1", Comment="b"), part("R2", Comment="c"), part("R3", Comment="c"), part("R4", Comment="d")])
    rows = bomdiff.group(bomdiff.compare(old, new))
    assert [(r.status, r.cells["designator"][0][0]) for r in rows] == [("changed", "R1"), ("added", "R2-R3"), ("added", "R4")]
    assert rows[1].cells["designator"] == [("R2-R3", "new")] and rows[1].cells["quantity"] == [("2", "new")]


def test_designators_sort_naturally(monkeypatch):
    bom = bom_from(monkeypatch, [part("R10"), part("R2"), part("R1")])
    assert [r.cells["designator"][0][0] for r in bomdiff.compare(bom, bom)] == ["R1", "R2", "R10"]


def test_formulas_and_comments_show_the_parameters_they_name_including_the_projects(monkeypatch):
    parameters = project(parameters={"ProjASMNum": "ASM-001613", "ProjASMRev": "01"})
    bom = bom_from(monkeypatch, [
        part("ASM1", **{"Item Number": "=ProjASMNum+'-01-'+ProjASMRev", "Comment": "=Value", "Value": "10k"}),
        part("R3", Comment="=Missing"),
    ], project_bytes=parameters)
    assert sorted((c["item"], c["name"]) for c in bom.components.values()) == [("", "=Missing"), ("ASM-001613-01-01", "10k")]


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
    assert bom.components["J1"]["mpn"] == "5-1" and bom.components["J1"]["manufacturer"] == "TE"


def test_a_stale_bomdoc_borrows_the_manufacturer_from_the_other_sides_bomdoc_instead_of_showing_blanks(monkeypatch):
    fresh = "\r\n".join([
        "|RECORD=CatalogItem|UNIQUEID=lib\\RES|DESIGNITEMID=RES",
        "|RECORD=PartChoice|MANUFACTURER=Yageo|MANUFACTURERPARTNO=RC-A|SUPPLIER=DigiKey|SUPPLIERPARTNO=111-ND",
    ]).encode()
    stale = b"|RECORD=CatalogItem|UNIQUEID=lib\\OTHER|DESIGNITEMID=OTHER"
    parts = [part("R1", **{"Supplier 1": "DigiKey", "Supplier Part Number 1": "111-ND"})]
    monkeypatch.setattr(bomdiff, "_parse", lambda data, name: parts)
    inputs = lambda doc: bomdiff.Inputs(b"[Design]\r\n", {"main.SchDoc": b"x"}, [], {"hw/main.BomDoc": doc})
    old_in, new_in = inputs(stale), inputs(fresh)
    assert bomdiff.build_bom(old_in).components["R1"]["mpn"] == ""
    old, new = bomdiff.build_bom(old_in, new_in), bomdiff.build_bom(new_in, old_in)
    assert old.components["R1"]["mpn"] == new.components["R1"]["mpn"] == "RC-A"
    assert [r.status for r in bomdiff.compare(old, new)] == ["same"]


def test_the_most_common_manufacturer_part_fills_in_when_the_supplier_number_picks_none(monkeypatch):
    bomdoc = "\r\n".join([
        "|RECORD=CatalogItem|UNIQUEID=lib\\IC|DESIGNITEMID=IC",
        "|RECORD=PartChoice|MANUFACTURER=TI|MANUFACTURERPARTNO=IC-R|SUPPLIER=A|SUPPLIERPARTNO=1",
        "|RECORD=PartChoice|MANUFACTURER=TI|MANUFACTURERPARTNO=IC-R|SUPPLIER=B|SUPPLIERPARTNO=2",
        "|RECORD=PartChoice|MANUFACTURER=TI|MANUFACTURERPARTNO=IC-T|SUPPLIER=C|SUPPLIERPARTNO=3",
    ]).encode()
    bom = bom_from(monkeypatch, [part("U1", libref="IC", **{"Supplier Part Number 1": "9-unknown"})], {"x.BomDoc": bomdoc})
    assert bom.components["U1"]["mpn"] == "IC-R" and bom.components["U1"]["manufacturer"] == "TI"


def test_yageo_and_yageo_group_are_one_manufacturer(monkeypatch):
    a = bom_from(monkeypatch, [part("R1", **{"Manufacturer 1": "Yageo"})])
    b = bom_from(monkeypatch, [part("R1", **{"Manufacturer 1": "Yageo Group"})])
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
    assert "<th>Manufacturer Part Number</th>" in page and "<th>Supplier" not in page and "<ins>C1</ins>" in page and "col-resize" in page and "id=\"group\" checked" in page and "<table class='grouped'>" in page and "<table class='single'>" in page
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


def test_the_bom_can_be_added_to_a_normal_diff_and_is_left_out_when_it_did_not_change(repo, tmp_path):
    out = tmp_path / "all"
    assert cli.main(["diff", "--no-open", "--bom", "--out", str(out), "HEAD~1", "HEAD", "--", "hw"]) == 0
    index = (out / "index.html").read_text(encoding="utf-8")
    assert "main.SchDoc" in index and "hw/board.PrjPcb (BOM)" in index
    page = next(p for p in out.glob("file-*.html") if "Manufacturer Part Number" in p.read_text(encoding="utf-8"))
    assert "<ins>C1</ins>" in page.read_text(encoding="utf-8")

    plain = tmp_path / "plain"
    assert cli.main(["diff", "--no-open", "--out", str(plain), "HEAD~1", "HEAD", "--", "hw"]) == 0
    assert "(BOM)" not in (plain / "index.html").read_text(encoding="utf-8")

    # a revision pair whose BOM is the same adds nothing
    (repo / "hw" / "note.txt").write_text("x")
    run("git", "add", ".", cwd=repo)
    run("git", "commit", "-qm", "v3", cwd=repo)
    same = tmp_path / "same"
    cli.main(["diff", "--no-open", "--bom", "--out", str(same), "HEAD~1", "HEAD", "--", "hw"])
    assert not same.exists() or "(BOM)" not in (same / "index.html").read_text(encoding="utf-8")

import subprocess
from pathlib import Path

import pytest

from altium_visual_diff import cli, textdocs
from altium_visual_diff.altium import NotAltiumError, diff_snapshots

PROJECT = """[Design]
Version=1.0
HierarchyMode=0
OutputPath=

[Preferences]
PrefsVaultGUID=

{documents}
[Configuration1]
Name=Sources
ParameterCount=0
ConstraintFileCount=0
"""


def project(*sheets, extra=""):
    docs = "".join(f"[Document{i}]\nDocumentPath={s}\nAnnotationEnabled=1\n\n" for i, s in enumerate(sheets, 1))
    return (PROJECT.format(documents=docs) + extra).replace("\n", "\r\n").encode()


def changes(old: bytes | None, new: bytes | None, name: str):
    snap = textdocs.snapshot_text
    return diff_snapshots(snap(old, name) if old else None, snap(new, name) if new else None)


def test_inserting_a_sheet_in_a_project_is_one_addition_not_a_renumbering():
    old = project("A.SchDoc", "B.SchDoc", "C.PcbDoc")
    new = project("New.SchDoc", "A.SchDoc", "B.SchDoc", "C.PcbDoc")
    result = changes(old, new, "p.PrjPcb")
    assert [(c.section, c.action, c.label) for c in result] == [("Documents", "added", "New.SchDoc")]


def test_a_changed_project_option_and_a_changed_document_setting_are_listed_with_old_and_new_values():
    old = project("A.SchDoc")
    new = project("A.SchDoc").replace(b"HierarchyMode=0", b"HierarchyMode=2").replace(b"AnnotationEnabled=1", b"AnnotationEnabled=0")
    result = {(c.section, c.label): c.details for c in changes(old, new, "p.PrjPcb")}
    assert result[("Settings", "Design")] == ["HierarchyMode: 0 -> 2"]
    assert result[("Documents", "A.SchDoc")] == ["AnnotationEnabled: 1 -> 0"]


def test_files_that_are_not_what_their_extension_says_are_rejected():
    with pytest.raises(NotAltiumError):
        textdocs.snapshot_text(b"just some text", "x.PrjPcb")
    with pytest.raises(NotAltiumError):
        textdocs.snapshot_text(b"[Design]\nA=1", "x.BomDoc")


def test_utf8_bom_and_utf16_are_decoded():
    text = "[Design]\nName=\u00e9t\u00e9\n"
    assert "\u00e9t\u00e9" in str(textdocs.snapshot_text(text.encode("utf-8-sig"), "a.PrjPcb"))
    assert "\u00e9t\u00e9" in str(textdocs.snapshot_text(text.encode("utf-16"), "a.PrjPcb"))


OUTJOB = """[OutputJobFile]
Version=1.0

[OutputGroup1]
Name=Job1.OutJob
OutputMedium1=PDF
OutputMedium1_Type=Publish
OutputMedium2=Folder Structure
OutputMedium2_Type=GeneratedFiles
{outputs}
[PublishSettings]
OutputFilePath1=
ZoomLevel1=50
OpenOutput1=0
OutputFilePath2=
ZoomLevel2=75
OpenOutput2=0
"""


def outjob(*outputs):
    lines = []
    for i, (name, enabled_pdf) in enumerate(outputs, 1):
        lines += [f"OutputType{i}=Schematic Print", f"OutputName{i}={name}", f"OutputEnabled{i}=1",
                  f"OutputEnabled{i}_OutputMedium1={enabled_pdf}", f"OutputEnabled{i}_OutputMedium2=0",
                  f"PageOptions{i}=Record=PageOptions|PrintScale=0.68|Copies=1"]
    return OUTJOB.format(outputs="\n".join(lines) + "\n").encode()


def test_output_job_outputs_are_matched_by_name_not_by_position():
    old = outjob(("Prints", 1), ("Gerbers", 0))
    new = outjob(("BOM", 1), ("Prints", 1), ("Gerbers", 1))
    result = {(c.action, c.label): c.details for c in changes(old, new, "j.OutJob")}
    assert ("added", "Job1.OutJob \u203a BOM (Schematic Print)") in result
    assert result[("changed", "Job1.OutJob \u203a Gerbers (Schematic Print)")] == ["Enabled for PDF: 0 -> 1"]
    assert len(result) == 2


def test_numbered_settings_of_an_output_job_are_compared_per_item_and_records_are_expanded():
    old = outjob(("Prints", 1))
    new = outjob(("Prints", 1)).replace(b"PrintScale=0.68", b"PrintScale=0.9").replace(b"ZoomLevel2=75", b"ZoomLevel2=100")
    details = {c.label: c.details for c in changes(old, new, "j.OutJob")}
    assert details["PublishSettings #2"] == ["ZoomLevel: 75 -> 100"]
    assert details["Job1.OutJob \u203a Prints (Schematic Print)"] == ["PageOptions.PrintScale: 0.68 -> 0.9"]


BOM = (
    "|RECORD=BOM|VERSION=2|FILENAME=C:\\a.$$$|DATE=09.11.2022|TIME=21:22:58|CURRENCY=USD\r\n"
    "|RECORD=VisibleOrderOptions|VISIBLEORDER=Line #=54!Comment=52!Designator={width}\r\n"
    "|RECORD=CatalogItem|UNIQUEID=Lib\\R1|DESIGNITEMID=R1|COMPONENTPARAMETERS=Comment=10k,\"Library Name=Lib\",Footprint={footprint}"
    "|NOTE=first line\r\nsecond line|CUSTOMPARAMETERS=\r\n"
    "|RECORD=PartChoiceGroups|GROUPBYFIELDCOUNT=0\r\n"
    "|RECORD=PartChoice|SUPPLIER=Digi-Key|SUPPLIERPARTNO=123-ND|BESTUNITPRICE={price}\r\n"
)


def bom(width="80", footprint="0603", price="0.1", date="09.11.2022"):
    return BOM.format(width=width, footprint=footprint, price=price).replace("09.11.2022", date).encode()


def test_bom_changes_are_listed_per_component_parameter_part_choice_and_column():
    result = {(c.section, c.label): c.details for c in changes(bom(), bom(width="95", footprint="0805", price="0.2"), "b.BomDoc")}
    assert result[("Components", "Lib\\R1")] == ["parameter Footprint: 0603 -> 0805"]
    assert result[("Part choices", "Lib\\R1 \u203a Digi-Key 123-ND")] == ["BESTUNITPRICE: 0.1 -> 0.2"]
    assert result[("BOM settings", "VisibleOrderOptions")] == ["VISIBLEORDER column Designator: 80 -> 95"]


def test_a_bom_that_was_only_saved_again_has_no_differences():
    assert changes(bom(), bom(date="10.11.2022"), "b.BomDoc") == []


def test_bom_values_spanning_lines_stay_with_their_record():
    props = textdocs.snapshot_text(bom(), "b.BomDoc")["Components"]["Lib\\R1"]["props"]
    assert props["NOTE"] == "first line\nsecond line"
    assert props["parameter Comment"] == "10k"


def test_project_structure_records_are_identified_by_document():
    text = b"Record=TopLevelDocument|FileName=Top.SchDoc|SheetNumber=1\r\nRecord=NoMainPathDocument|SourceDocument=Top.SchDoc|FileName=Sub.SchDoc|SheetNumber={n}\r\n"
    result = changes(text.replace(b"{n}", b"2"), text.replace(b"{n}", b"3"), "x.PrjPcbStructure")
    assert [(c.section, c.label, c.details) for c in result] == [("NoMainPathDocument", "Top.SchDoc \u203a Sub.SchDoc", ["SheetNumber: 2 -> 3"])]


# ----------------------------------------------------------------------------- through the command line

def run(*args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    run("git", "init", "-q", cwd=root)
    run("git", "config", "user.email", "t@example.com", cwd=root)
    run("git", "config", "user.name", "Test", cwd=root)
    monkeypatch.chdir(root)
    monkeypatch.delenv("GIT_PREFIX", raising=False)
    (root / "board.PrjPcb").write_bytes(project("A.SchDoc"))
    (root / "assembly.BomDoc").write_bytes(bom())
    (root / "notes.txt").write_text("not an Altium file")
    run("git", "add", ".", cwd=root)
    run("git", "commit", "-qm", "v1", cwd=root)
    return root


def test_the_diff_command_makes_a_text_page_for_project_files_and_boms(repo, tmp_path):
    (repo / "board.PrjPcb").write_bytes(project("New.SchDoc", "A.SchDoc"))
    (repo / "assembly.BomDoc").write_bytes(bom(footprint="0805"))
    (repo / "notes.txt").write_text("changed")
    out = tmp_path / "out"
    assert cli.main(["diff", "--no-open", "--out", str(out), "HEAD"]) == 0

    pages = {p.name: p.read_text(encoding="utf-8") for p in out.glob("file-*.html")}
    assert len(pages) == 2
    project_page = next(t for t in pages.values() if "New.SchDoc" in t)
    assert "Documents (1)" in project_page and "New.SchDoc" in project_page
    assert "class='tadd'" in project_page and "DocumentPath=New.SchDoc" in project_page
    assert 'id="drawing"' not in project_page
    bom_page = next(t for t in pages.values() if "Footprint" in t)
    assert "parameter Footprint: 0603 -&gt; 0805" in bom_page
    index = (out / "index.html").read_text(encoding="utf-8")
    assert "drawing:" not in index


def test_a_new_project_file_is_shown_as_added(repo, tmp_path):
    (repo / "other.PrjPcb").write_bytes(project("X.SchDoc"))
    run("git", "add", "other.PrjPcb", cwd=repo)
    out = tmp_path / "out"
    assert cli.main(["diff", "--no-open", "--out", str(out), "--cached"]) == 0
    assert "X.SchDoc" in next(out.glob("file-*.html")).read_text(encoding="utf-8")


def test_textdiff_prints_a_unified_diff_of_the_text(repo, capsys):
    (repo / "board.PrjPcb").write_bytes(project("A.SchDoc").replace(b"HierarchyMode=0", b"HierarchyMode=1"))
    assert cli.main(["textdiff", "HEAD"]) == 0
    shown = capsys.readouterr().out
    assert "-HierarchyMode=0" in shown and "+HierarchyMode=1" in shown


def test_schematic_and_pcb_templates_are_rendered_like_documents(tmp_path):
    pytest.importorskip("altium_monkey")
    from altium_visual_diff.altium import PCB, SCH, kind_for, render_bytes
    from helpers import make_sch

    make_sch(tmp_path / "sheet.SchDoc", variant=1)
    assert kind_for("x.SchDot") == SCH and kind_for("x.PcbDot") == PCB
    assert "<svg" in render_bytes((tmp_path / "sheet.SchDoc").read_bytes(), "template.SchDot").svg

def test_every_diff_gets_its_own_report_folder_and_old_ones_are_pruned(repo, monkeypatch):
    base = Path(run("git", "rev-parse", "--absolute-git-dir", cwd=repo).stdout.strip()) / "altium-diff"
    (repo / "board.PrjPcb").write_bytes(project("New.SchDoc", "A.SchDoc"))
    assert cli.main(["diff", "--no-open", "HEAD"]) == 0
    (repo / "board.PrjPcb").write_bytes(project("Other.SchDoc", "A.SchDoc"))
    assert cli.main(["diff", "--no-open", "HEAD"]) == 0

    runs = sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: (p / "index.html").stat().st_mtime_ns)
    assert len(runs) == 2
    # the first report is still complete, with its own file list and its own content
    for folder in runs:
        assert (folder / "index.html").exists() and (folder / "file-1.html").exists()
    assert "New.SchDoc" in (runs[0] / "file-1.html").read_text(encoding="utf-8")
    assert "Other.SchDoc" in (runs[1] / "file-1.html").read_text(encoding="utf-8")

    # old runs are pruned, but a young one (maybe still open in a tab) is kept
    monkeypatch.setattr(cli, "RUNS_TO_KEEP", 3)
    monkeypatch.setattr(cli, "RECENT_SECONDS", 0)
    for i in range(5):
        (base / f"2020010{i}-000000-abcd").mkdir()
    cli._run_dir(base)
    assert len([p for p in base.iterdir() if p.is_dir()]) == 2

def test_compare_two_files_outside_any_repository_labels_them_and_writes_a_report(tmp_path, monkeypatch):
    a, b = tmp_path / "v1" / "board.PrjPcb", tmp_path / "v2" / "board.PrjPcb"
    a.parent.mkdir()
    b.parent.mkdir()
    a.write_bytes(project("A.SchDoc"))
    b.write_bytes(project("A.SchDoc", "B.SchDoc"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    assert cli.main(["compare", "--no-open", str(a), str(b)]) == 0
    runs = list((tmp_path / "tmp" / "altium-diff").iterdir())
    assert len(runs) == 1
    index = (runs[0] / "index.html").read_text(encoding="utf-8")
    assert "board.PrjPcb (v1 -&gt; v2)" in index          # same file name: the folders tell the two apart
    assert str(a) in index and str(b) in index              # the subtitle has the full paths
    assert "B.SchDoc" in (runs[0] / "file-1.html").read_text(encoding="utf-8")

def test_a_missing_library_in_the_tool_is_reported_with_what_to_do(tmp_path):
    from altium_visual_diff.report import build_error_report

    report = build_error_report("a.PcbDoc", "M", "No module named 'altium_monkey.sch_compiled_design'", 1, tmp_path)
    assert "Install-AltiumVcs.ps1" in report.error and "No module named" in report.error
    assert "Install-AltiumVcs" not in build_error_report("a.PcbDoc", "M", "bad record", 2, tmp_path).error

def test_git_difftool_handles_project_files_output_jobs_and_boms(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTIUM_VCS_NO_OPEN", "1")
    monkeypatch.chdir(tmp_path)
    old, new = tmp_path / "old.PrjPcb", tmp_path / "new.PrjPcb"
    old.write_bytes(b"[Design]\r\nVersion=1.0\r\n\r\n[Document1]\r\nDocumentPath=A.SchDoc\r\n")
    new.write_bytes(b"[Design]\r\nVersion=1.0\r\n\r\n[Document1]\r\nDocumentPath=A.SchDoc\r\n\r\n[Document2]\r\nDocumentPath=B.SchDoc\r\n")
    monkeypatch.setattr(cli, "_default_out", lambda name: tmp_path / name)
    assert cli.main(["difftool", str(old), str(new), "board.PrjPcb", "--no-open"]) == 0
    assert "B.SchDoc" in (tmp_path / "altium-difftool" / "board.PrjPcb" / "file-1.html").read_text(encoding="utf-8")

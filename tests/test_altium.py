import re

from altium_monkey import AltiumPcbDoc

from altium_visual_diff.altium import diff_snapshots, dump_snapshot, render_bytes, render_file, render_pair, sniff_kind
from altium_visual_diff.svgdiff import diff_svg

from helpers import make_pcb, make_sch


def _changes(old, new):
    return {(c.section, c.action, c.label) for c in diff_snapshots(old.snapshot, new.snapshot)}


def test_pcb_semantic_and_diff(tmp_path):
    a = make_pcb(tmp_path / "a.PcbDoc", variant=1)
    b = make_pcb(tmp_path / "b.PcbDoc", variant=2)
    old, new = render_pair(a.read_bytes(), b.read_bytes(), "x.PcbDoc")
    changes = _changes(old, new)
    assert ("components", "added", "C1") in changes
    assert not any(c[1] == "removed" for c in changes if c[0] == "components")
    nets = {c.label: c for c in diff_snapshots(old.snapshot, new.snapshot) if c.section == "nets"}
    assert any("vias: 0 -> 1" in d for d in nets["VCC"].details)
    _, stats = diff_svg(old.svg, new.svg)
    assert stats.added > 0 and stats.same > 0


def test_pcb_diff_survives_bounding_box_growth(tmp_path):
    """altium-monkey rebases SVG coordinates to each file's bounds; the pair must share a frame."""
    a = make_pcb(tmp_path / "a.PcbDoc")
    doc = AltiumPcbDoc.from_file(str(a))
    doc.add_track((-3000, 700), (-2500, 700), width_mils=10, net="GND")
    doc.add_track((900, 3000), (900, 3500), width_mils=10, net="GND")
    doc.save(str(tmp_path / "b.PcbDoc"))
    old, new = render_pair(a.read_bytes(), (tmp_path / "b.PcbDoc").read_bytes(), "x.PcbDoc")
    _, stats = diff_svg(old.svg, new.svg)
    assert stats.added == 2 and stats.removed == 0 and stats.same > 5
    # Independent renders of the same two files would not line up:
    _, unaligned = diff_svg(render_file(a).svg, render_file(tmp_path / "b.PcbDoc").svg)
    assert unaligned.same == 0


def test_pcb_mechanical_pairs_are_tagged(tmp_path):
    doc = AltiumPcbDoc.from_file(str(make_pcb(tmp_path / "a.PcbDoc")))
    doc.set_mechanical_layer_pair("Mechanical 13", "Mechanical 14")
    doc.add_track((100, 100), (500, 100), width_mils=5, layer="Mechanical 13")
    doc.add_track((100, 150), (500, 150), width_mils=5, layer="Mechanical 14")
    doc.add_track((100, 200), (500, 200), width_mils=5, layer="Mechanical 1")
    doc.save(str(tmp_path / "b.PcbDoc"))
    svg = render_file(tmp_path / "b.PcbDoc").svg
    assert re.search(r'id="layer-MECHANICAL13"[^>]*data-layer-pair="\d+" data-layer-side="top"', svg)
    assert re.search(r'id="layer-MECHANICAL14"[^>]*data-layer-pair="\d+" data-layer-side="bottom"', svg)
    assert not re.search(r'id="layer-MECHANICAL1"[^>]*data-layer-pair', svg)


def test_pcb_identical_files_have_no_changes(tmp_path):
    a = render_file(make_pcb(tmp_path / "a.PcbDoc"))
    b = render_file(make_pcb(tmp_path / "b.PcbDoc"))
    assert diff_snapshots(a.snapshot, b.snapshot) == []
    _, stats = diff_svg(a.svg, b.svg)
    assert stats.added == stats.removed == 0


def test_schematic_semantic_and_diff(tmp_path):
    old = render_file(make_sch(tmp_path / "a.SchDoc", variant=1))
    new = render_file(make_sch(tmp_path / "b.SchDoc", variant=2))
    changes = _changes(old, new)
    assert any(c[0] == "net labels" and c[1] == "added" and c[2].startswith("SIG_B") for c in changes)
    assert any(c[0] == "components" and c[1] == "added" and c[2].startswith("C1") for c in changes)
    _, stats = diff_svg(old.svg, new.svg)
    assert stats.added > 0 and stats.removed == 0


def test_dump_is_stable_and_sniffing_works(tmp_path):
    path = make_pcb(tmp_path / "a.PcbDoc")
    text = dump_snapshot(render_file(path).snapshot)
    assert "[components]" in text and "R1" in text
    assert sniff_kind(path.read_bytes()) == "pcb"
    assert sniff_kind(make_sch(tmp_path / "a.SchDoc").read_bytes()) == "schematic"


def test_primitives_of_a_polygon_pour_are_tagged_but_plane_edges_and_free_copper_are_not(tmp_path):
    pcb = AltiumPcbDoc()
    pcb.set_outline_rectangle_mils(0, 0, 2000, 1500)
    for index, polygon in enumerate((3, 0xFFFE, 0xFFFF)):
        track = pcb.add_track((200, 200 + 100 * index), (1000, 200 + 100 * index), width_mils=10)
        track.polygon_index = polygon   # 3: a hatch track of polygon 3; 0xFFFE: edge of an internal plane; 0xFFFF: ordinary copper
    path = tmp_path / "board.PcbDoc"
    pcb.save(str(path))
    svg = render_bytes(path.read_bytes(), "board.PcbDoc").svg
    assert re.findall(r'data-polygon="(\d+)"', svg) == ["3"]


def test_layer_names_lose_the_meaningless_board_layer_stack_prefix():
    from altium_visual_diff.altium import _tidy_layer_names

    svg = '<g data-layer-display-name="Board Layer Stack Bottom Overlay" data-layer-custom-name="Board Layer Stack Bottom Solder" data-layer-token="BOTTOMOVERLAY">'
    assert _tidy_layer_names(svg) == '<g data-layer-display-name="Bottom Overlay" data-layer-custom-name="Bottom Solder" data-layer-token="BOTTOMOVERLAY">'
    assert _tidy_layer_names('data-layer-display-name="Top Overlay"') == 'data-layer-display-name="Top Overlay"'


def test_change_list_entries_carry_their_section_and_key_so_the_viewer_can_link_them_to_the_drawing():
    from altium_visual_diff.altium import Change
    from altium_visual_diff.report import _changes_html

    page = _changes_html([Change("components", "changed", "U6", "U6", ["footprint: A -> B"]), Change("nets", "added", "GND", "GND")])
    assert "<li data-section='components' data-key='U6'>" in page and "<li data-section='nets' data-key='GND'>" in page


def test_schematic_component_groups_are_tagged_with_their_designator():
    from types import SimpleNamespace as NS

    from altium_visual_diff.altium import _annotate_schematic_components

    r1, r2 = NS(unique_id="ABCDEFGH"), NS(unique_id="ZZZZZZZZ")
    doc = NS(components=[r1, r2], designators=[NS(parent=r1, text="R1"), NS(parent=r2, text=None)])
    svg = '<g id = "ABCDEFGH" ><g id = "XXXXXXXX" ></g></g><g id = "ZZZZZZZZ" ></g>'
    assert _annotate_schematic_components(svg, doc) == '<g id = "ABCDEFGH" data-designator="R1" ><g id = "XXXXXXXX" ></g></g><g id = "ZZZZZZZZ" ></g>'
    assert _annotate_schematic_components(svg, NS(components=[], designators=[])) == svg


def test_reports_of_drawn_documents_know_their_kind_and_designators_and_xref_lists_them(tmp_path):
    import json

    from altium_visual_diff.altium import Rendered
    from altium_visual_diff.report import compose_file_report, write_index, write_xref

    snapshot = {"components": {"R1": {"label": "R1", "props": {}}, "R1#2": {"label": "R1", "props": {}}, "C4": {"label": "C4", "props": {}}}}
    sch = Rendered("schematic", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><g id="scene"/></svg>', snapshot)
    report, page = compose_file_report("a/Main.Sch", "M", sch, sch)
    assert report.kind == "schematic" and report.designators == ["C4", "R1"] and 'data-kind="schematic"' in page
    (tmp_path / "file-1.html").write_text(page, encoding="utf-8")
    report.page = "file-1.html"
    write_xref([report], tmp_path)
    data = json.loads((tmp_path / "xref.js").read_text(encoding="utf-8").split("=", 1)[1].rstrip(";\n "))
    assert data == [{"page": "file-1.html", "kind": "schematic", "label": "a/Main.Sch", "designators": ["C4", "R1"]}]

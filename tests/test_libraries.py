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


# ----------------------------------------------------------------------------- re-saved libraries

from altium_visual_diff import libnormal  # noqa: E402

HEADER_OLD = ["FontIdCount=2", "FontName1=Times New Roman", "Size1=10", "FontName2=Arial", "Size2=12", "Bold2=T", "LibRef1=R1", "PartCount1=1"]
HEADER_NEW = ["FontIdCount=3", "FontName1=Arial", "Size1=12", "Bold1=T", "FontName2=Times New Roman", "Size2=10", "FontName3=Courier", "Size3=8", "LibRef1=R1", "LibRef2=C1"]


def component(order, *, font, unique, index, extra=()):
    records = {
        "name": ["blk text  ; Parameter", "  RECORD=41", f"  FontID={font}", "  Name=MFG_PN", "  Text=ABC-1", f"  UniqueID={unique}", f"  IndexInSheet={index}"],
        "pin": ["blk text  ; Pin", "  designator=1", "  x=10", "  y=20"],
        "tag": ['byte 02  ; #19 Pad on Top Layer "18"', "blk rec pad.main", "  layer = Top Layer", "  x = 5mil", "  template_link_guid_b = {A}", "  format_marker = 0x12"],
    }
    lines = ['@@ "Data"']
    for key in order:
        lines += records[key]
    return lines + list(extra)


def test_a_resaved_component_has_no_differences_but_a_real_edit_is_found():
    a = libnormal.parse_blocks(component(["name", "pin", "tag"], font=1, unique="AAAAAAAA", index=3), libnormal.fonts_of(HEADER_OLD))
    b = libnormal.parse_blocks(component(["tag", "pin", "name"], font=2, unique="BBBBBBBB", index=9), libnormal.fonts_of(HEADER_NEW))
    # reordered records, new random ids and positions, renumbered fonts (FontID 1 was Times New Roman 10, and so is 2 now): same content
    assert libnormal.signature(a) == libnormal.signature(b)

    edited = libnormal.parse_blocks(component(["name", "pin", "tag"], font=1, unique="CCCCCCCC", index=3, extra=["blk text  ; Pin", "  designator=2"]), libnormal.fonts_of(HEADER_OLD))
    assert libnormal.signature(a) != libnormal.signature(edited)
    other_font = libnormal.parse_blocks(component(["name", "pin", "tag"], font=3, unique="AAAAAAAA", index=3), libnormal.fonts_of(HEADER_NEW))
    assert libnormal.signature(a) != libnormal.signature(other_font)


def test_object_list_names_records_by_content_not_by_random_id():
    blocks = libnormal.parse_blocks(component(["name", "pin", "tag"], font=1, unique="BWAUYNGY", index=1), libnormal.fonts_of(HEADER_OLD))
    labels = [e["label"] for table in libnormal.snapshot(blocks).values() for e in table.values()]
    assert "Parameter MFG_PN" in labels
    assert not any("BWAUYNGY" in label for label in labels)


def test_the_zero_pin_margin_stream_is_a_format_upgrade_not_an_edit():
    margin = ['@@ "Sym/PinVerticalMarginData"', "blk pin flag=1", "  PINDESIGNATORVERTICALMARGIN=0", "blk text", "  HEADER=PinVerticalMarginData"]
    assert libnormal.signature(libnormal.parse_blocks(margin)) == libnormal.signature([])
    real = ['@@ "Sym/PinVerticalMarginData"', "blk pin flag=1", "  PINDESIGNATORVERTICALMARGIN=4"]
    assert libnormal.signature(libnormal.parse_blocks(real)) != libnormal.signature([])


def test_changed_parts_drops_components_that_only_differ_by_what_a_save_rewrites(pcblibs, monkeypatch):
    streams = {"old": component(["name", "pin"], font=1, unique="AAAAAAAA", index=1), "new": component(["pin", "name"], font=1, unique="ZZZZZZZZ", index=7)}
    sides = {pcblibs[0]: "old", pcblibs[1]: "new"}
    monkeypatch.setattr(libraries, "_part_text_lines", lambda buf, part: streams[sides[buf]] if part != libraries.HEADER else HEADER_OLD)
    assert libraries.changed_parts(*pcblibs) == [("C0402", "A")]   # R0603 differs in bytes but not in content
    streams["new"] = component(["pin", "name"], font=1, unique="ZZZZZZZZ", index=7, extra=["blk text  ; Pin", "  designator=9"])
    assert libraries.changed_parts(*pcblibs) == [("C0402", "A"), ("R0603", "M")]


def test_section_keys_of_slash_named_symbols_point_at_the_sanitized_storage():
    # Altium writes the 31 character key before replacing "/" with "_" in the storage name
    from altium_monkey.altium_schlib_container import _SchLibBudget, _SchLibReadLimits, _parse_section_keys

    raw = (b"|KeyCount=1|LibRef0=U_MICROCHIP-DSPIC30F5011-30I/PT|SectionKey0=U_MICROCHIP-DSPIC30F5011-30I/PT\x00")
    keys = _parse_section_keys(len(raw).to_bytes(4, "little") + raw, _SchLibBudget(_SchLibReadLimits()))
    assert keys.by_libref == {"U_MICROCHIP-DSPIC30F5011-30I/PT": "U_MICROCHIP-DSPIC30F5011-30I_PT"}
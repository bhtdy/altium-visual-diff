"""Builders for small synthetic Altium documents used by the tests."""

from __future__ import annotations

from pathlib import Path

from altium_monkey import (
    AltiumPcbDoc,
    AltiumPcbLib,
    AltiumSchDoc,
    AltiumSchLib,
    SchPointMils,
    SchRectMils,
    make_sch_net_label,
    make_sch_note,
    make_sch_pin,
    make_sch_wire,
    Rotation90,
)


def make_pcblib(path: Path, *, extend_from: Path | None = None) -> Path:
    """A footprint library; with `extend_from`, that library plus an extra pad and footprint (same ids everywhere else)."""
    if extend_from is None:
        lib = AltiumPcbLib()
        fp = lib.add_footprint("R0603")
        fp.add_pad(designator="1", position_mils=(-30, 0), width_mils=30, height_mils=35)
        fp.add_pad(designator="2", position_mils=(30, 0), width_mils=30, height_mils=35)
        fp.add_track((-40, 30), (40, 30), width_mils=6)
        lib.add_footprint("SOT23").add_pad(designator="1", position_mils=(-40, -30), width_mils=25, height_mils=20)
    else:
        lib = AltiumPcbLib(str(extend_from))
        next(f for f in lib.footprints if f.name == "R0603").pads[0].top_width += 100000  # 10 mil wider
        lib.add_footprint("C0402").add_pad(designator="1", position_mils=(0, 0), width_mils=20, height_mils=20)
    lib.save(str(path))
    return path


def make_schlib(path: Path, *, extend_from: Path | None = None) -> Path:
    if extend_from is None:
        lib = AltiumSchLib()
        res = lib.add_symbol("RES")
        res.add_object(make_sch_pin(designator="1", name="A", location_mils=SchPointMils(0, 0)))
        res.add_object(make_sch_pin(designator="2", name="B", location_mils=SchPointMils(600, 0), orientation=Rotation90.DEG_180))
        lib.add_symbol("CAP").add_object(make_sch_pin(designator="1", name="P", location_mils=SchPointMils(0, 0)))
    else:
        lib = AltiumSchLib(str(extend_from))
        next(s for s in lib.symbols if s.name == "RES").add_object(make_sch_pin(designator="3", name="C", location_mils=SchPointMils(300, 300)))
        lib.add_symbol("LED").add_object(make_sch_pin(designator="1", name="K", location_mils=SchPointMils(0, 0)))
    lib.save(str(path))
    return path


def make_pcb(path: Path, *, variant: int = 1) -> Path:
    pcb = AltiumPcbDoc()
    pcb.set_outline_rectangle_mils(0, 0, 2000, 1500)
    pcb.add_net("GND")
    pcb.add_net("VCC")
    pcb.add_track((200, 200), (1000, 200), width_mils=10, net="GND")
    pcb.add_track((200, 400), (1000, 400), width_mils=10, net="VCC")
    pcb.add_via(position_mils=(1000, 200), diameter_mils=30, hole_size_mils=15, net="GND")
    pcb.add_pad(designator="1", position_mils=(300, 800), width_mils=60, height_mils=60, net="GND")
    pcb.add_component(designator="R1", footprint="R0603", position_mils=(300, 800))
    if variant == 2:
        pcb.add_track((1000, 400), (1500, 900), width_mils=12, net="VCC")
        pcb.add_via(position_mils=(1500, 900), diameter_mils=30, hole_size_mils=15, net="VCC")
        pcb.add_component(designator="C1", footprint="C0603", position_mils=(1200, 1100))
    pcb.save(str(path))
    return path


def make_sch(path: Path, *, variant: int = 1) -> Path:
    sch = AltiumSchDoc()
    sch.add_object(make_sch_wire(points_mils=[SchPointMils(1000, 1000), SchPointMils(2000, 1000)]))
    sch.add_object(make_sch_net_label(location_mils=SchPointMils(1000, 1000), text="SIG_A"))
    sch.add_object(make_sch_note(bounds_mils=SchRectMils.from_corners_mils(3000, 3000, 4200, 2600), text="Hello"))
    sch.add_component("RES", designator="R1", x=1500, y=1500)
    if variant == 2:
        sch.add_object(make_sch_wire(points_mils=[SchPointMils(2000, 1000), SchPointMils(2000, 2000)]))
        sch.add_object(make_sch_net_label(location_mils=SchPointMils(2000, 2000), text="SIG_B"))
        sch.add_component("CAP", designator="C1", x=2500, y=1800)
    sch.save(str(path))
    return path

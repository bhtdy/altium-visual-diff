"""Builders for small synthetic Altium documents used by the tests."""

from __future__ import annotations

from pathlib import Path

from altium_monkey import (
    AltiumPcbDoc,
    AltiumSchDoc,
    SchPointMils,
    SchRectMils,
    make_sch_net_label,
    make_sch_note,
    make_sch_wire,
)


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

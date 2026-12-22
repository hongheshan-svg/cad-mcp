"""Test the drawing skill on a dimensioned synthetic DXF, including wrong handedness."""
import math
from pathlib import Path
from runpy import run_path

import pytest

from cadmcp.ir import PartSpec

check = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_angle_flat.py"))["check"]


def test_angle_flat_uses_declared_frame_and_matches_every_entity(tmp_path):
    spec = PartSpec(name="Angle", part_no="A", title="Angle", material="SPCC", category="sheet_metal",
                    base=dict(type="sheet_metal", thickness=2, bend_radius=2, k_factor=.5,
                              profile=dict(shape="rect", width=40, height=60),
                              flanges=[dict(edge="front", length=25)]),
                    features=[dict(feature="hole", name="Adjust", type="slot", face="top",
                                   positions=[[-7, 12]], size=4, slot_length=10, slot_angle=0)])
    file = tmp_path / "angle.dxf"

    def line(x1, y1, x2, y2, layer="0"):
        return f"0\nLINE\n8\n{layer}\n10\n{x1}\n20\n{y1}\n11\n{x2}\n21\n{y2}\n"

    def arc(x, start, end):
        return f"0\nARC\n8\n0\n10\n{x}\n20\n12\n40\n2\n50\n{start}\n51\n{end}\n"

    def write(items):
        file.write_text("0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n"
                        + "".join(items) + "0\nENDSEC\n0\nEOF\n", encoding="ascii")

    bottom = 30 - (60 + 25 - 8 + 1.5*math.pi)
    bend = bottom + 25 - 4 + .75*math.pi
    outline = [line(-20, bottom, 20, bottom), line(20, bottom, 20, 30),
               line(-20, 30, 20, 30), line(-20, bottom, -20, 30)]
    sides = [line(2, 10, 12, 10), line(12, 14, 2, 14)]
    slots = sides + [arc(2, 90, 270), arc(12, 270, 90)]
    fold = line(20, bend, -20, bend, "BEND_DOWN")
    write(outline + [fold] + slots)
    report = check(spec, file, projection="-xy")
    assert report["matched_entities"] == 9 and report["slots"][0]["center_mm"] == [7, 12]
    rounded = PartSpec.model_validate({**spec.model_dump(), "features": [
        *spec.features, dict(feature="fillet", name="Corners", edges="sheet_metal_free_corners", size=2)]})

    def corner(x, y, start, sweep=90):
        return f"0\nARC\n8\n0\n10\n{x}\n20\n{y}\n40\n2\n50\n{start}\n51\n{start+sweep}\n"

    straight = [line(-18, bottom, 18, bottom), line(20, bottom+2, 20, 28),
                line(18, 30, -18, 30), line(-20, 28, -20, bottom+2)]
    arcs = [corner(18, bottom+2, 270), corner(18, 28, 0), corner(-18, 28, 90), corner(-18, bottom+2, 180)]
    write(straight + arcs + [fold] + slots)
    assert check(rounded, file, projection="-xy")["matched_entities"] == 13
    write(straight + arcs[:-1] + [corner(-18, bottom+2, 180, 180), fold] + slots)
    with pytest.raises(ValueError, match="free corner"):
        check(rounded, file, projection="-xy")
    write(outline + [fold] + slots)
    with pytest.raises(ValueError):
        check(spec, file, projection="xy")
    for wrong in ([fold] + slots[:-1], [fold] + slots + [slots[1]], [fold] + slots[:-1] + [arc(12, 90, 270)],
                  [line(20, bend, -20, bend, "BEND_UP")] + slots, [fold] + slots[:-1] + [arc(12.75, 270, 90)]):
        write(outline + wrong)
        with pytest.raises(ValueError):
            check(spec, file, projection="-xy")

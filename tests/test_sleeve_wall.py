import math
import re

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_pdf import bind_review, compare_text
from cadmcp.learn.step_plate import draft_plate
from cadmcp.sleeve_wall import sleeve_walls
from test_plate_pdf import sheet
from test_step_shoulders import sample


def test_envelope_can_trigger_without_changing_pilot(tmp_path):
    source = tmp_path / "plate.stp"
    raw = sample(plate=True, bore=True, sleeve=True)
    # Translate the entire second bore and its sleeve by -6.25 along X.
    raw = re.sub(rb"(CARTESIAN_POINT\('',\()(1[3-7](?:\.\d+)?),0\.,",
                 lambda m: m[1]+str(float(m[2])-6.25).encode()+b",0.,", raw)
    source.write_bytes(raw)
    draft = draft_plate(source, name="Review", material="Q235")
    wall, = draft["sleeve_walls"]
    assert wall["pilot_wall_mm"] == 2.15 and wall["envelope_wall_mm"] == 1.75
    assert wall["envelope_limit"] == "Seats1[0]"
    assert draft["part"]["properties"]["CADMCP_REVIEW"] == "hold"
    review = compare_text(draft, "plate", sheet("1- 10 5.7\n5.5 THRU\nM4"))
    assert review["issues"] == ["sleeve_envelope_thin"]
    bind_review(draft, dict(review, pdf_sha256="a"*64))
    assert draft["status"] == "hold" and any("1.75 mm" in n for n in draft["drawing"]["notes"])
    assert draft["part"]["features"][1]["size"] == 3.2


def test_side_seat_corner_and_simultaneous_expansion(tmp_path):
    source = tmp_path / "plate.stp"
    source.write_bytes(sample(plate=True, side=True, sleeve=True))
    draft = draft_plate(source, name="Review", material="Q235")
    part = draft["part"]
    part["features"][1]["positions"] = [[8, 6.7]]
    sleeve, = draft["coaxial_surfaces"]
    sleeve["center_uv_mm"] = [8, 6.7]
    resolved = resolve_part(PartSpec.model_validate(part))
    wall, = sleeve_walls(resolved, [sleeve])
    assert wall["envelope_limit"] == "Seats1[0].seat"
    assert wall["envelope_wall_mm"] == pytest.approx(math.sqrt(10)-2)
    with pytest.raises(ValueError, match="distinct"):
        sleeve_walls(resolved, [sleeve, sleeve])
    part["features"][1]["positions"].append([12, 6.7])
    resolved = resolve_part(PartSpec.model_validate(part))
    second = dict(sleeve, center_uv_mm=[12, 6.7], shell=999)
    walls = sleeve_walls(resolved, [sleeve, second])
    assert all(w["assessment"] == "contact" and w["pilot_wall_mm"] == 0.8 for w in walls)

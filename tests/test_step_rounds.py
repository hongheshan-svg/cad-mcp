import math

import pytest
import yaml

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_pdf import compare_text
from cadmcp.learn.production_titles import SAMPLE_A4, configure_title_blocks
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from cadmcp.learn.step_rounds import round_features
from cadmcp.render_svg import _plate_outline
from test_plate_pdf import sheet
from test_plate_readback import _reading
from test_step_shoulders import sample


def plate(tmp_path, data):
    path = tmp_path / "plate.stp"
    path.write_bytes(data)
    return draft_plate(path, name="Trial", material="Q235")


def test_rounded_plate_readback(tmp_path):
    draft = plate(tmp_path, sample(plate=True, rounded=True))
    spec = PartSpec.model_validate(draft["part"])
    part = resolve_part(spec)
    volume = (55*34 - 25*(1-math.pi/4))*10 - math.pi*(25*5.7+2.75**2*4.3)
    assert part.volume_mm3 == pytest.approx(volume)
    assert part.finishes[0]["edge_points"] == [(35, 21, 5)]
    assert any(op.op == "fillet" for op in compile_part(spec, part))
    pts = _plate_outline(part)
    assert (35, 21) not in pts and (35, 16) in pts and (30, 21) in pts
    data = _reading()
    data["volume_mm3"] = volume
    data["walls"][-1] = dict(reversed=False, closed=False, diameter_mm=10, area_mm2=25*math.pi,
                             arcs=[dict(diameter_mm=10, center_mm=[30, 16, z]) for z in (0, 10)],
                             lines=[[(x, y, 0), (x, y, 10)] for x, y in [(35, 16), (30, 21)]])
    for i, z in enumerate((0, 10)):
        data["planes"][i][1] = [(35, -13, z), (35, 16, z)]
        data["planes"][i][2] = [(30, 21, z), (-20, 21, z)]
    assert check_saved_plate(part, data)["status"] == "review_only"
    data["walls"][-1]["reversed"] = True
    assert "round_wall_mismatch" in check_saved_plate(part, data)["issues"]
    data["walls"][-1]["reversed"] = False
    data["walls"][-1]["arcs"][1]["center_mm"][0] = 29
    assert check_saved_plate(part, data)["status"] == "hold"


def test_concavity_and_bad_rims(tmp_path):
    points = [(0, 0), (30, 0), (30, 10), (10, 10), (10, 30), (0, 30)]
    rounds = {(10, 10): (5, [(15, 10), (10, 15)], False)}
    assert round_features(points, rounds, 8)[0]["points"] == [(10, 10, 4)]
    with pytest.raises(ValueError, match="orientation"):
        round_features(points, {(10, 10): (5, [(15, 10), (10, 15)], True)}, 8)
    data = sample(plate=True, rounded=True)
    with pytest.raises(ValueError, match="quarter-circle"):
        plate(tmp_path, data.replace(b"30,16,4.3", b"31,16,4.3"))


def test_outside_sheet_never_creates_a_hole(tmp_path):
    draft = plate(tmp_path, sample(plate=True, free_sheet=40))
    assert len(draft["part"]["features"]) == 1
    assert not draft["coaxial_surfaces"] and draft["status"] == "hold"
    assert draft["detached_surfaces"][0]["center_xy_mm"] == [40, 0]
    local = SAMPLE_A4.model_dump(mode="json")
    local["model"]["label"] = "模型文件名"
    blocks = tmp_path / "title_blocks.yaml"
    blocks.write_text(yaml.safe_dump({"a4": local}, allow_unicode=True), encoding="utf-8")
    text = sheet("10+0.10\n+0.04").replace("模型名称", "模型文件名")
    try:
        configure_title_blocks(blocks)
        review = compare_text(draft, "plate", text)
    finally:
        configure_title_blocks(None)
    assert review["pdf_limits"][0]["seat_candidates"] == ["Seats1"]
    assert "detached_surface_outside_stock" in review["issues"]
    for offset in (15, 36, 37):
        with pytest.raises(ValueError, match="no unique smaller bore"):
            plate(tmp_path, sample(plate=True, free_sheet=offset))


def test_free_sheet_orientation_does_not_relax_solid_rules(tmp_path):
    data = sample(plate=True, bore=True, free_sheet=15)
    start = data.rindex(b"CYLINDRICAL_SURFACE")
    end = data.index(b"OPEN_SHELL", start)
    sheet_data = data[start:end]
    assert sheet_data.count(b"ADVANCED_FACE") == 2
    outward = b"".join(line.replace(b",.F.)", b",.T.)") + b";" if b"ADVANCED_FACE" in line
                       else line + b";" for line in sheet_data.split(b";"))[:-1]
    result = plate(tmp_path, data[:start]+outward+data[end:])
    assert len(result["coaxial_surfaces"]) == 1
    assert not result["detached_surfaces"]
    with pytest.raises(ValueError):
        plate(tmp_path, sample(plate=True, external=True))

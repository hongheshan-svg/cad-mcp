import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_pdf import bind_review, compare_text
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate, _shared_pilots
from cadmcp.learn.step_shoulders import measure_step_shoulders
from cadmcp.section import SectionPlan, geometry
from test_plate_pdf import sheet
from test_plate_readback import _reading
from test_step_shoulders import sample


@pytest.fixture
def draft(tmp_path):
    path = tmp_path / "plate.stp"
    path.write_bytes(sample(plate=True, opposed=True))
    return draft_plate(path, name="Plate", material="Q235")


def test_reciprocal_pilots_only():
    holes = measure_step_shoulders(sample(plate=True, opposed=True))["candidates"]
    assert len(_shared_pilots(holes)) == 2
    holes[0]["exits_mm"] = [(0, 0, 2)]
    with pytest.raises(ValueError, match="inconsistent"):
        _shared_pilots(holes)


def test_shared_pilot_volume_section_and_cut_order(draft):
    spec = PartSpec.model_validate(draft["part"])
    part = resolve_part(spec)
    assert part.volume_mm3 == pytest.approx(55*34*12 - math.pi*(25*5.7+2.75**2*4.3+16*2))
    assert len(draft["registration"]["sites"]) == 2
    for site in draft["registration"]["sites"]:
        assert site["web_matches"] and site["planned_web_mm"] == pytest.approx(4.3)
    sec = geometry(part, SectionPlan("A", "full", "front", "top", [(-20, 35, 0)]))
    void, = sec["voids"]
    assert sorted({(abs(x), round(z, 3)) for x, _, z in void}) == [
        (2.75, 5.7), (2.75, 10), (4, 10), (4, 12), (5, 0), (5, 5.7)]
    for features in [spec.features, list(reversed(spec.features))]:
        model = spec.model_copy(update={"features": features})
        cuts = [op.args["diameter"] for op in compile_part(model, resolve_part(model)) if op.op == "sketch_circles"]
        assert cuts[0] == 5.5 and sorted(cuts) == [5.5, 8, 10]
    draft["part"]["features"][1]["positions"].append((15, 0))
    model = PartSpec.model_validate(draft["part"])
    pilots = [op.args["points"] for op in compile_part(model, resolve_part(model))
              if op.op == "sketch_circles" and op.args["diameter"] == 5.5]
    assert pilots == [[(0, 0, 0)], [(15, 0, 12)]]


@pytest.mark.parametrize("index", [0, 1, 2])
def test_slot_does_not_overwrite_seat_pairs(draft, index):
    draft["part"]["features"].insert(index, dict(feature="hole", name="Slot", type="slot", size=4,
                                                 depth="through", face="top", positions=[[18, 5]],
                                                 slot_length=6, slot_angle=90))
    spec = PartSpec.model_validate(draft["part"])
    ops = compile_part(spec, resolve_part(spec))
    assert sum(op.op == "sketch_slot_uv" for op in ops) == 1
    assert sorted(op.args["diameter"] for op in ops if op.op == "sketch_circles") == [5.5, 8, 10]


def test_readback_requires_shared_span_and_both_annuli(draft):
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    data = _reading()
    data["volume_mm3"] = part.volume_mm3
    data["planes"][1] = [[(x, y, 12) for x, y, _ in pair] for pair in data["planes"][1]]
    data["walls"][2].update(diameter_mm=8, area_mm2=math.pi*16,
                            arcs=[dict(center_mm=[0, 0, z], diameter_mm=8) for z in (10, 12)])
    data["annuli"].append(dict(center_mm=[0, 0, 10], normal=[0, 0, 1], inner_diameter_mm=5.5,
                               outer_diameter_mm=8, area_mm2=math.pi*(16-2.75**2)))
    result = check_saved_plate(part, data)
    assert result["status"] == "review_only" and result["matched"] == 2
    data["walls"][1]["arcs"][0]["center_mm"][2] = 12
    assert check_saved_plate(part, data)["matched"] == 0
    data["walls"][1]["arcs"][0]["center_mm"][2] = 10
    data["annuli"].pop()
    assert check_saved_plate(part, data)["status"] == "hold"


def test_pitch_limit_and_count_candidates_are_not_instructions(draft):
    text = sheet("M14*1.5\n1- 10+0.08\n+0.03\n2- 8")
    result = compare_text(draft, "plate", text)
    assert result["pdf_threads"][0]["pitch_candidate_mm"] == 1.5
    assert result["pdf_limits"][0]["seat_candidates"] == ["Seats1"]
    assert result["step_seats"][1]["pdf_count_candidates"] == [2]
    bind_review(draft, dict(result, pdf_sha256="a"*64))
    assert draft["status"] == "hold"
    assert any("+0.08/+0.03" in n for n in draft["drawing"]["notes"])
    assert len(draft["part"]["features"]) == 2

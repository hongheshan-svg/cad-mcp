"""Registered products drive one nominal opening and a separately checked contact patch."""
import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity, translate
from cadmcp.jaw_fit import JawFit, design_jaws
from cadmcp.jaw_pickup import _sweep
from test_jaw_fit import drive, request


def study(keys=("case",), **changes):
    source = request().drive.model_dump()
    parts = {k: dict(source=source, drive_from_product_mm=identity(), error_mm=.1, min_area_mm2=10) for k in keys}
    setup = dict(basis="fixture", products=parts, travel_mm=2, reserve_mm=.4, entry_mm=.5,
                 overhang_mm=1, shoulder_clearance_mm=1, min_tip_mm=3, increment_mm=.1)
    return request(opening_mm=None, reach_mm=None, pickup=setup | changes)


def box(x=-39, y=-12, z=-3, length=4, width=24, height=6):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), length, width, height).Shape()


def test_product_and_manual_opening_cannot_conflict():
    with pytest.raises(ValidationError, match="derives"):
        request(pickup=study().pickup)
    with pytest.raises(ValidationError, match="both"):
        request(opening_mm=None)
    with pytest.raises(ValidationError):
        study(products={})


def test_outward_step_derived_from_the_solid_and_exact_contact(drive):
    r = design_jaws(study(), drive, products={"case": box()})
    assert r["trial"] and r["issues"] == []
    sheet = r["trial"]["assembly_drawing"]
    assert sheet["model"] == "JawFitTrial" and sheet["title_block"]["designer"] == "AI"
    assert sheet["balloons"] and sheet["bom_table"]
    plan = r["pickup"]
    assert plan["opening_mm"] == 23 and plan["open_span_mm"] == 27
    assert plan["reach_mm"] == 10 and r["parameters"]["StepIn"] == -1.5
    assert plan["required_travel_mm"] == 1.1
    assert all(b["slider"]["clear"] and b["finger"]["clear"] for b in plan["empty_travel"])
    row = plan["products"]["case"]
    assert row["contact_from_export_mm"] == [.4, .6]
    assert row["open_gap_lower_mm"] == 1.4
    assert [side["area_mm2"] for side in row["sides"]] == pytest.approx([24, 24])
    assert not plan["static_assembly_includes_product"] and not r["motion_authorized"]


def test_smallest_sets_closing_largest_sets_travel_and_farthest_sets_reach(drive):
    shapes = dict(a=box(), b=box(x=-42, y=-11, width=22))
    result = design_jaws(study(shapes, travel_mm=2.1), drive, products=shapes)
    assert result["pickup"]["opening_mm"] == 21
    assert result["pickup"]["reach_mm"] == 13
    assert "trial" in result
    blocked = design_jaws(study(shapes, travel_mm=2.099999), drive, products=shapes)
    assert blocked["pickup"]["issues"] == ["stroke"]
    assert "trial" not in blocked


def test_same_width_short_ribs_cannot_qualify_or_be_fixed_by_width(drive):
    shapes = dict(body=box(), cap=box(length=1))
    result = design_jaws(study(shapes), drive, products=shapes)
    assert "trial" not in result and "contact_area" in result["pickup"]["issues"]
    cap = result["pickup"]["products"]["cap"]
    assert all(v["flat_limit_insufficient"] and v["flat_limit_mm2"] == 6 for v in cap["sides"])
    assert not result["pickup"]["products"]["body"]["sides"][0]["flat_limit_insufficient"]


def test_orientation_and_live_product_registration_are_required(drive):
    with pytest.raises(ValueError, match="registered"):
        design_jaws(study(), drive)
    req = study()
    req.pickup.products["case"].drive_from_product_mm = translate(0, 1, 0)
    with pytest.raises(ValueError, match="centre"):
        design_jaws(req, drive, products={"case": box()})
    with pytest.raises(ValidationError):
        JawFit.model_validate(dict(study().model_dump(), reach_mm=10))


def test_rim_misses_finger_or_hits_shoulder(drive):
    off_axis = design_jaws(study(), drive, products={"case": box(z=8)})
    side = off_axis["pickup"]["products"]["case"]["sides"][0]
    assert side["area_mm2"] == 0 and not side["flat_limit_insufficient"]
    assert "trial" not in off_axis
    hit = design_jaws(study(), drive, products={"case": box(x=-34)})
    assert "product_shoulder" in hit["pickup"]["issues"] and "trial" not in hit
    thin = design_jaws(study(min_tip_mm=4.501), drive, products={"case": box()})
    assert "tip_stock" in thin["issues"] and "trial" not in thin


def test_interior_collision_between_clear_endpoints_fails_closed():
    pytest.importorskip("OCP")
    moving = box(y=0, width=.01)
    fixed = box(y=.491, width=.02)
    result = _sweep(moving, fixed, 1, 4)
    assert not result["clear"] and result["checks"] > 1
    assert _sweep(moving, fixed, -1, 4)["clear"]


def test_small_product_needs_an_inward_step_and_two_contact_faces(drive):
    shapes = {"case": box(y=-8, width=16)}
    result = design_jaws(study(), drive, products=shapes)
    assert result["trial"] and result["parameters"]["StepIn"] == 2.5
    faces = result["pickup"]["products"]["case"]["sides"]
    assert [v["contact_at_mm"] for v in faces] == pytest.approx([.5, .5])
    assert all(v["area_mm2"] > 10 for v in faces)


def test_a_curved_product_is_not_credited_with_a_flat_patch(drive):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    rod = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(-39, 0, 0), gp_Dir(1, 0, 0)), 12, 4).Shape()
    result = design_jaws(study(), drive, products={"case": rod})
    assert "trial" not in result and "contact_area" in result["pickup"]["issues"]
    assert all(s["flat_limit_mm2"] == 0 for s in result["pickup"]["products"]["case"]["sides"])

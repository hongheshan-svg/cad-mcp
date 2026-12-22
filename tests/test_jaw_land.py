"""A recessed support can be reachable even if the outside ribs are too small."""
import pytest

from cadmcp.jaw_fit import design_jaws
from test_jaw_fit import drive
from test_jaw_pickup import box, study


def setup(**overrides):
    land = dict(width_mm=4, side_error_mm=.25, axial_error_mm=.05,
                end_gap_mm=.15, relief_gap_mm=.3, min_length_mm=1.5)
    return study(land=land | overrides)


def ribbed(*, obstruction=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    shape = box(y=-11, width=22)
    for z in (-4, 3):
        rib = box(y=-12.5, width=25, z=z, height=1)
        shape = BRepAlgoAPI_Fuse(shape, rib).Shape()
    if obstruction:
        # Beyond the intended contact, but in the axial insertion path.
        tip = box(x=-35, y=-12.5, length=.5, width=25)
        shape = BRepAlgoAPI_Fuse(shape, tip).Shape()
    return {"case": shape}


def test_recessed_contact_uses_real_area_and_conservative_placement(drive):
    shapes = ribbed()
    assert "trial" not in design_jaws(study(), drive, products=shapes)
    r = design_jaws(setup(), drive, products=shapes)
    assert not r["issues"] and not r["motion_authorized"]
    assert [f["feature"] for f in r["trial"]["part"]["features"]] == ["boss", "boss", "hole"]
    assert [c["place"]["rotate"][0] for c in r["trial"]["assembly"]["components"][1:]] == [-90, 90]
    study_result = r["pickup"]
    land = study_result["land"]
    assert land["height_mm"] == 1.9 and land["length_mm"] == 4.8
    assert land["min_area_mm2"] == 15
    sides = study_result["products"]["case"]["sides"]
    assert [i["area_mm2"] for i in sides] == pytest.approx([15.2, 15.2])
    assert [i["rib_gap_lower_mm"] for i in sides] == pytest.approx([.3, .3])
    assert "trial" not in design_jaws(setup(width_mm=2), drive, products=shapes)


def test_nominal_area_is_not_enough_if_axial_placement_can_miss(drive):
    req = setup()
    req.pickup.products["case"].min_area_mm2 = 15.01
    result = design_jaws(req, drive, products=ribbed())
    assert "land_area" in result["pickup"]["issues"] and "trial" not in result


def test_axial_path_controls_stroke_even_with_clear_final_contact(drive):
    req = setup()
    shapes = ribbed(obstruction=True)
    blocked = design_jaws(req, drive, products=shapes)
    assert {"axial_entry", "stroke"} <= set(blocked["pickup"]["issues"])
    assert "trial" not in blocked
    req.pickup.travel_mm = 2.6
    result = design_jaws(req, drive, products=shapes)
    assert result["trial"]
    row = result["pickup"]["products"]["case"]
    assert row["open_gap_lower_mm"] == .5
    assert all(s["local_open_gap_lower_mm"] > .5 for s in row["sides"])


def test_corridor_must_fit_both_faces_and_lateral_allowance(drive):
    with pytest.raises(ValueError, match="opposed"):
        design_jaws(setup(width_mm=5.6), drive, products=ribbed())
    with pytest.raises(ValueError, match="narrower"):
        design_jaws(setup(width_mm=12), drive, products=ribbed())
    a = study(("one", "two"), land=setup().pickup.land)
    with pytest.raises(ValueError, match="exactly one"):
        design_jaws(a, drive, products={"one": box(), "two": box()})

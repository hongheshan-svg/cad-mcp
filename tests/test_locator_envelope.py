import math

import pytest

from cadmcp.learn.locator_walls import measure_locators
from cadmcp.locator_envelope import LocatorEnvelope, locator_pair


def limits(**changes):
    return LocatorEnvelope.model_validate(dict(dict(pin_max_mm=3.99, round_min_mm=4, slot_width_min_mm=4,
        pitch_error_mm=.1, transverse_error_mm=.006, slot_span_loss_mm=.02), **changes))


def seats():
    return [dict(kind="round", pin_mm=[0, 0], center_mm=[0, 0]),
            dict(kind="slot", pin_mm=[40, 0], end_centers_mm=[[39.5, 0], [40.5, 0]])]


def test_free_translation_is_not_the_centered_condition():
    r = locator_pair(seats()[::-1], limits())
    assert r["aligned"] and r["pin_pitch_mm"] == 40
    assert r["status"] == "positive_margin" and r["centered_status"] == "interference_possible"
    assert r["required_translation_mm"] == pytest.approx(.001)
    assert r["combined_margin_mm"] == pytest.approx(.004)
    assert locator_pair(seats(), None)["status"] == "missing_limits"
    assert locator_pair(seats(), limits(transverse_error_mm=.01))["status"] == "zero_margin"
    assert locator_pair(seats(), limits(transverse_error_mm=.012))["required_translation_mm"] is None


def test_slot_end_and_crosswise_error_are_coupled():
    r = locator_pair(seats(), limits(pitch_error_mm=.499))
    assert r["worst_center_distance_to_segment_mm"] == pytest.approx(math.hypot(.009, .006))
    assert r["status"] == "interference_possible"
    rows = seats()
    rows[1]["end_centers_mm"] = [[40, -.5], [40, .5]]
    r = locator_pair(rows, limits())
    assert not r["aligned"] and r["slot_angle_to_pitch_deg"] == pytest.approx(90)
    assert r["status"] == "interference_possible"


def test_measured_eccentricity_and_undersized_hole():
    rows = seats()
    rows[0]["center_mm"] = [0, -.005]
    assert locator_pair(rows, limits())["combined_margin_mm"] == pytest.approx(-.001)
    assert locator_pair(seats(), limits(round_min_mm=3.98, slot_width_min_mm=4.2))["status"] == "interference_possible"
    with pytest.raises(ValueError, match="span loss"):
        locator_pair(rows, limits(slot_span_loss_mm=1))
    with pytest.raises(ValueError, match="one verified"):
        locator_pair(rows[:1], limits())


def _carrier(interrupted=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    def cylinder(x):
        return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, 8, -1), gp_Dir(0, 0, 1)), 2, 13).Shape()

    base = BRepPrimAPI_MakeBox(60, 16, 20).Shape()
    slot = BRepPrimAPI_MakeBox(gp_Pnt(9.5, 6, -1), 1, 4, 13).Shape()
    for tool in (cylinder(50), slot, cylinder(9.5), cylinder(10.5)):
        base = BRepAlgoAPI_Cut(base, tool).Shape()
    if interrupted:
        # The central probe still travels 12 mm, but a side relief interrupts one wall.
        notch = BRepPrimAPI_MakeBox(gp_Pnt(12.25, 7.8, 5), 2, .4, 1).Shape()
        base = BRepAlgoAPI_Cut(base, notch).Shape()
    from cadmcp.learn.step_wall_distance import _items
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopoDS import TopoDS
    solid, = _items(base, TopAbs_SOLID, getattr(TopoDS, "Solid_s", None) or TopoDS.Solid)
    return solid


def test_complete_wall_matches_swept_capsule():
    probes = [dict(center_mm=[x, 8, 0], depth_mm=12) for x in (10, 50)]
    r = measure_locators(_carrier(), probes, 4, limits())
    assert r["slot_span_mm"] == pytest.approx(1)
    assert r["seats"][1]["wall_area_mm2"] == pytest.approx((4*math.pi+2)*12)
    assert r["aligned"]
    with pytest.raises(ValueError, match="incomplete"):
        measure_locators(_carrier(True), probes, 4, limits())
    probes[0]["center_mm"][1] += .1
    with pytest.raises(ValueError, match="missing"):
        measure_locators(_carrier(), probes, 4, limits())

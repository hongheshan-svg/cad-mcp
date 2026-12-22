"""Moving washer geometry on synthetic plates. No service load is inferred."""
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.arc_adjustment import ArcAdjustment
from cadmcp.learn.arc_slot import inspect_arc_slots
from cadmcp.learn.arc_washer import inspect_washers
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from test_arc_slot import cut, plate, tool


def setup(plate_end=None):
    stock = plate() if plate_end is None else _box(-22, plate_end, -22, 22, 0, 9)
    body = cut(stock, tool(-45, 45))
    q = ArcAdjustment(basis="synthetic", pivot_mm=(2., -1.), allowance_mm=.1, required_deg=(-45, 45),
                      pins=[dict(name="rod", center_mm=[14., -1.], max_diameter_mm=2.2)])
    return body, inspect_arc_slots(body)["slots"], q


@pytest.mark.parametrize("side,z", [("-Z", 0), ("+Z", 9)])
def test_bilateral_continuous_bound_and_independent_samples(side, z):
    body, slots, q = setup()
    report = inspect_washers(body, slots, q, 8, 3.5, side=side)
    assert report["passed"] and not report["issues"]
    row, = report["rows"]
    assert row["seat_mm"] == pytest.approx(z)
    assert row["area_lower_mm2"] == report["min_area_lower_mm2"] > 0
    assert row["inner_side"]["area_lower_mm2"] > 0 and row["outer_side"]["area_lower_mm2"] > 0
    assert row["outside_mm2"] < 1e-6 and row["other_openings_mm2"] < 1e-6
    assert row["edge_gap_mm"] == pytest.approx(3.9) and row["other_opening_gap_mm"] is None
    assert [s["turn_deg"] for s in row["samples"]] == [-45, 0, 45]
    assert row["area_lower_mm2"] < min(v["nominal_area_mm2"] for v in row["samples"])
    assert not report["load_verified"] and not report["motion_authorized"] and not report["production_release"]
    json.dumps(report, allow_nan=False)


def test_float_shrinks_washer_support_without_reducing_pin_travel():
    body, slots, q = setup()
    base = inspect_washers(body, slots, q, 8, 3.5)
    free = inspect_washers(body, slots, q, 8, 3.5, float_mm=.5)
    assert free["passed"] and q.allowance_mm == .1
    a, b = base["rows"][0], free["rows"][0]
    assert b["samples"] == a["samples"]
    assert 0 < b["area_lower_mm2"] < a["area_lower_mm2"]
    assert b["effective_outer_radius_mm"] == pytest.approx(a["effective_outer_radius_mm"]-.5)
    assert b["excluded_half_band_mm"] == pytest.approx(a["excluded_half_band_mm"]+.5)
    assert b["swept_disk_mm2"] > a["swept_disk_mm2"]


def test_neighbor_hole_hit_only_between_nominal_samples():
    body, slots, q = setup()
    baseline = inspect_washers(body, slots, q, 8, 3.5)
    t = math.radians(22.5)
    point = (2+14.5*math.cos(t), -1+14.5*math.sin(t), 0.)
    modified = cut(body, _cylinder(point, (0, 0, 1), .4, -1, 11))
    report = inspect_washers(modified, slots, q, 8, 3.5)
    row, = report["rows"]
    assert not report["passed"] and "other_opening" in row["issues"]
    assert row["other_openings_mm2"] == pytest.approx(math.pi*.4**2)
    assert row["area_lower_mm2"] < baseline["min_area_lower_mm2"]
    assert [v["nominal_area_mm2"] for v in row["samples"]] == pytest.approx(
        [v["nominal_area_mm2"] for v in baseline["rows"][0]["samples"]])


def test_edge_overhang_and_bearing_loss_are_flagged():
    body, slots, q = setup(16.5)
    report = inspect_washers(body, slots, q, 8, 3.5)
    row, = report["rows"]
    assert not report["passed"] and "outer_edge" in row["issues"] and row["outside_mm2"] > 1
    body, slots, q = setup()
    report = inspect_washers(body, slots, q, 4, 3.8)
    assert not report["passed"] and report["min_area_lower_mm2"] == 0
    assert set(report["rows"][0]["issues"]) == {"inner_side_unproven", "outer_side_unproven"}


def test_tangency_of_expanded_envelope_requires_review_even_without_area_loss():
    row, = inspect_washers(*setup(18.1), 8, 3.5)["rows"]
    assert row["outside_mm2"] < 1e-5 and row["edge_gap_mm"] < 1e-5
    assert "outer_edge" in row["issues"]


def test_associates_slots_to_current_body_and_respects_registered_travel():
    body, slots, q = setup()
    result = inspect_washers(plate(), slots, q, 8, 3.5)
    assert not result["passed"] and result["rows"][0]["issues"] == ["seat_registration"]
    changed = [dict(slots[0], start_deg=-90.)]
    assert not inspect_washers(body, changed, q, 8, 3.5)["passed"]
    over = q.model_copy(update={"required_deg": (-60., 60.)})
    result = inspect_washers(body, slots, over, 8, 3.5)
    assert not result["passed"] and result["issues"] == [dict(reason="insufficient_common_travel")]
    assert "pin_fit" in inspect_washers(body, slots, q, 8, 2)["rows"][0]["issues"]


@pytest.mark.parametrize("kw", [dict(side="Y"), dict(float_mm=-.1), dict(inner_mm=0), dict(outer_mm=3),
                                 dict(outer_mm=float("nan")), dict(float_mm=True)])
def test_invalid_envelope(kw):
    with pytest.raises(ValueError):
        inspect_washers(*setup(), **(dict(outer_mm=8, inner_mm=3.5) | kw))

"""A history register is evidence, not a thread identification or a release."""
from copy import deepcopy
import json
import math
from types import SimpleNamespace

import pytest

from cadmcp.arc_reference import ArcReference, compare_reference


def hole(name, angle, pilot=10.2):
    a = math.radians(angle)
    return dict(name=name, center_mm=[100+60*math.cos(a), -25+60*math.sin(a)], pilot_mm=pilot)


def setup_case(*holes, span=15., tolerance=.1):
    ref = ArcReference(basis="archived callout", thread="M12", holes=holes, center_tolerance_mm=tolerance)
    q = SimpleNamespace(reference_pattern=ref, pivot_mm=(100., -25.), allowance_mm=.25,
                        required_deg=(-10., 10.), kits={"new": SimpleNamespace(thread="M10"),
                                                       "same": SimpleNamespace(thread="M12")})
    slots = [dict(center_mm=q.pivot_mm, radius_mm=60, width_mm=13., start_deg=a-span, end_deg=a+span,
                  through=True) for a in (0, 180)]
    rows = {"new": dict(centers_mm=[[59.75, 0], [-59.75, 0]], issues=["existing"]),
            "same": dict(centers_mm=[[60, 0], [-60, 0]], issues=[])}
    return q, slots, rows


def test_only_full_motion_distinguishes_same_circle_holes_and_exposes_other_thread():
    q, slots, rows = setup_case(hole("other", -90, 6.8), hole("b", 180), hole("a", 0, 10.5),
                               hole("begin", 15))
    old = deepcopy(rows)
    evidence = compare_reference(q, slots, rows)
    json.dumps(evidence, allow_nan=False)
    assert rows == old
    assert evidence["zero_pose"]["status"] == "ambiguous"
    assert evidence["zero_pose"]["by_slot"] == [["a", "begin"], ["b"]]
    full = evidence["full_travel"]
    assert full["status"] == "unique" and full["examples"] == [["a", "b"]]
    assert full["unused"] == ["other", "begin"]
    assert full["common_deg"][0] < -15 and full["common_deg"][1] > 15
    assert evidence["holes"][2]["pilot_delta_mm"] == pytest.approx(.3)
    same, new = (evidence["candidates"][k] for k in ("same", "new"))
    assert same["thread_matches"] and same["issues"] == ["pilot_difference"]
    assert same["max_center_error_mm"] == pytest.approx(0., abs=1e-10)
    assert not new["thread_matches"] and new["issues"] == ["thread_changed", "center_offset", "pilot_difference"]
    assert new["max_center_error_mm"] == pytest.approx(.25)
    assert new["rows"][0]["center_mm"] == [159.75, -25.]
    assert new["rows"][0]["delta_mm"] == [-.25, 0.] and new["rows"][0]["pilot_delta_mm"] == 2.
    assert not new["rows"][0]["within_tolerance"]


def test_exact_register_still_does_not_authorize_interchange():
    q, slots, rows = setup_case(hole("a", 0), hole("b", 180), tolerance=.25)
    evidence = compare_reference(q, slots, rows)
    assert not evidence["candidates"]["same"]["issues"]
    assert all(row["within_tolerance"] for row in evidence["candidates"]["new"]["rows"])
    assert evidence["status"] == "hold" and not evidence["interchangeability_verified"]
    assert not evidence["motion_authorized"] and not evidence["thread_verified"] and not evidence["production_release"]


def test_ambiguous_travel_is_not_resolved_using_nearest_proposed_centers():
    result = compare_reference(*setup_case(hole("a", 0), hole("b", 180), hole("c", 20), span=35.))
    assert result["full_travel"]["status"] == "ambiguous"
    assert len(result["full_travel"]["examples"]) == 2
    assert result["candidates"]["same"]["issues"] == ["reference_ambiguous"]
    assert result["candidates"]["same"]["max_center_error_mm"] is None


def test_zero_pose_does_not_cover_signed_interval_and_reference_diameter_matters():
    q, slots, rows = setup_case(hole("a", 6), hole("b", 180))
    evidence = compare_reference(q, slots, rows)
    assert evidence["zero_pose"]["status"] == "unique" and evidence["full_travel"]["status"] == "none"
    assert "reference_none" in evidence["candidates"]["new"]["issues"]
    # A smaller assumed nominal diameter would give more room at the circular end.
    q.reference_pattern = q.reference_pattern.model_copy(update={"thread": "M10"})
    assert compare_reference(q, slots, rows)["full_travel"]["status"] == "unique"


def test_no_shared_pin_and_global_uniqueness_even_when_one_slot_has_two_choices():
    q, slots, rows = setup_case(hole("a", 0), hole("b", 180))
    slots[1] = dict(slots[0])
    assert compare_reference(q, slots, rows)["zero_pose"]["status"] == "none"
    slots[0].update(end_deg=195.)
    result = compare_reference(q, slots, rows)
    assert result["full_travel"]["by_slot"] == [["a", "b"], ["a"]]
    assert result["full_travel"]["examples"] == [["b", "a"]]


@pytest.mark.parametrize("changes", [
    dict(thread="M14"), dict(thread="M10x1"), dict(center_tolerance_mm=-.01),
    dict(holes=[hole("a", 0), hole("A", 180)]), dict(holes=[hole("b", 0), hole("c", 0)]),
    dict(holes=[hole("x", 0, 0)]),
])
def test_invalid_register(changes):
    with pytest.raises(ValueError):
        ArcReference.model_validate(dict(basis="text", thread="M12", holes=[hole("a", 0)],
                                         center_tolerance_mm=0.) | changes)

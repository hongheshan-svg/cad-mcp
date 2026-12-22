"""Whole-path screening, independent tool rejection and nominal jaw sensitivity."""
from copy import deepcopy
import math

import pytest

from cadmcp.clevis_design import GripCase, PinTool, RingEnvelope, jaw_screen


def jaw(**options):
    return PinTool(**(dict(name="A", jaw_width_mm=7.5, jaw_thickness_mm=3.3, tail_setback_mm=4.6,
                           open_per_side_mm=1.2, blade_thickness_mm=7, pad_radius_mm=3,
                           backoff_mm=1.5, reach_mm=120, margin_mm=.4, far_engagement_mm=2) | options))


def case(**options):
    return GripCase(**(dict(basis="sensitivity only", modulus_mpa=206000, bending_limit_mpa=90,
                            friction_min=.24, axial_demand_n=1.2, deflection_limit_mm=.4) | options))


def test_jaw_strength_and_slip_screen_are_conditional():
    old = jaw_screen(jaw(), case(friction_min=.192))
    assert old["contact_mm"] < .4 < old["tip_mm"]
    assert "jaw_deflection" in old["issues"]
    load = jaw_screen(jaw(), case())
    assert not load["strength_verified"] and not load["issues"]
    assert load["minimum_normal_per_jaw_n"] == pytest.approx(.6/.24)
    assert load["tip_mm"] == pytest.approx(load["contact_mm"]*1.0375)
    assert load["contact_mm"] == pytest.approx(math.hypot(.6*120**3/.24/(3*206000*(7.5*3.3**3/12)),
                                                       .6*120**3/(3*206000*(3.3*7.5**3/12))))
    assert load["axial_bound_n"] == pytest.approx(1.2*.4/load["tip_mm"])
    assert "jaw_deflection" in jaw_screen(jaw(), case(friction_min=.15))["issues"]
    assert "jaw_bending" in jaw_screen(jaw(), case(bending_limit_mpa=10))["issues"]
    assert jaw_screen(jaw(), None)["issues"] == ["load_case_missing"]


@pytest.mark.parametrize("invalid", [0, -1, True, math.inf, math.nan])
def test_invalid_grip_inputs(invalid):
    with pytest.raises(ValueError):
        jaw(margin_mm=invalid)
    with pytest.raises(ValueError):
        case(friction_min=invalid)


def test_reject_impossible_ring_motion():
    with pytest.raises(ValueError, match="smaller"):
        RingEnvelope(basis="test", shoulder_span_mm=24, groove_mm=1.1, root_diameter_mm=11.5,
                     ring_mm=1., envelope_radius_mm=11, opening_radius_mm=10, approach_mm=12)


@pytest.fixture(scope="module")
def scene():
    pytest.importorskip("OCP")
    from cadmcp.learn.clevis_body import make_clevis
    from cadmcp.learn.clevis_design import insertion
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape

    def cyl(r, a, b):
        return _cylinder((0, 0, 31), (1, 0, 0), r, a, b)

    def cut(a, b):
        return _solid(_cut_shape(a, b))

    pin = cyl(5, -22.5, 22.5)
    for a, b in [(-19.6, -18.5), (18.5, 19.6)]:
        pin = cut(pin, cut(cyl(6, a, b), cyl(4.8, a-1, b+1)))
    anchor = make_clevis(length_mm=96, width_mm=34, base_mm=21, corner_mm=5, web_mm=10,
                         ear_width_mm=28, ear_thickness_mm=11, gap_mm=15, height_mm=42,
                         tip_chamfer_mm=4, axle_z_mm=31, axle_bore_mm=10, pitch_mm=68,
                         clearance_bore_mm=11, head_bore_mm=18, recess_mm=11)
    models = dict(anchor=anchor, axle=pin, left=_box(-92, -66, -40, 40, 0, 62),
                  right=_box(66, 92, -40, 40, 0, 62), rear=_box(-50, 50, -64, -58, 0, 58))
    return models, insertion(models, (0, 31), 18.5, 10, 10)


def test_handoff_reaches_far_lug_before_release_and_keeps_pending(scene):
    from cadmcp.learn.pin_transfer import screen_tools

    result = screen_tools(*scene, [jaw()], case())
    assert result["candidate_indices"] == result["screened_indices"] == [0, 1]
    assert not result["installation_verified"] and not result["production_release"]
    for sign, row in zip((-1, 1), result["routes"]):
        assert row["handoff_dx_mm"] == sign*9
        assert row["initial_dx_mm"] == pytest.approx(sign*42.25)
        assert row["release_gap_mm"] == pytest.approx(.9)
        assert len(row["phases"]) == 9 and not row["issues"]


def test_thickness_release_collision_is_not_hidden_by_bare_sweep(scene):
    from cadmcp.learn.pin_transfer import screen_tools

    result = screen_tools(*scene, [jaw(jaw_thickness_mm=3.7)], case())
    assert not result["candidate_indices"]
    for row in result["routes"]:
        assert row["issues"] == ["lower_release"]


@pytest.mark.parametrize(("change", "reason"), [
    (dict(tail_setback_mm=2), "jaw_over_groove_or_tip"),
    (dict(jaw_width_mm=9), "insufficient_handoff_space"),
    (dict(open_per_side_mm=.1), "insufficient_tool_separation"),
    (dict(reach_mm=25), "tool_reach"),
    (dict(pad_radius_mm=5), "pad_too_large"),
    (dict(far_engagement_mm=12), "no_continuous_bearing"),
])
def test_contact_spacing_and_reach(scene, change, reason):
    from cadmcp.learn.pin_transfer import screen_tools

    result = screen_tools(*scene, [jaw(**change)], case())
    assert not result["screened_indices"]
    assert all(reason in r["issues"] for r in result["routes"])


def test_blade_blockage_and_no_load_case(scene):
    from cadmcp.learn.pin_transfer import screen_tools

    result = screen_tools(*scene, [jaw(blade_thickness_mm=36)], case())
    assert all("blade_entry" in r["issues"] for r in result["routes"])
    result = screen_tools(*scene, [jaw()])
    assert result["candidate_indices"] and not result["screened_indices"]
    assert result["issues"] == ["jaw_load_unproven"]
    access = deepcopy(scene[1])
    for path in access["paths"]:
        path["pin_blocked"] = ["other"]
    assert not screen_tools(scene[0], access, [jaw()], case())["routes"]


def test_local_steps_are_reopened_and_no_failed_route_published(scene):
    from hashlib import sha256
    from cadmcp.learn.pin_transfer import screen_tools, transfer_steps

    files = {}
    bad = [jaw(tail_setback_mm=2)]
    assert transfer_steps(*scene, bad, screen_tools(*scene, bad, case()), files.__setitem__) is None
    assert not files
    tools = [jaw()]
    report = screen_tools(*scene, tools, case())
    result = transfer_steps(*scene, tools, report, files.__setitem__)
    assert result["local_only"] and not result["production_release"]
    assert len(files) == len(result["stages"]) == 4
    for phase in result["stages"]:
        assert phase["readback"] and sha256(files[phase["file"]]).hexdigest() == phase["sha256"]
    _, handoff, opened, seated = result["stages"]
    assert handoff["bounds_mm"]["upper"][0][2] == pytest.approx(36)
    assert opened["bounds_mm"]["upper"][0][2] == pytest.approx(37.2)
    assert seated["bounds_mm"]["blade"][0][0] == pytest.approx(22.5)
    assert "upper" not in seated["bounds_mm"]

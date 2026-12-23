"""Grip screening uses two orthogonal pairs and never authorizes operation."""
import asyncio
import math

import pytest
from pydantic import ValidationError

from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway import server
from cadmcp.grip_drive import GripStudy, screen_grip
from cadmcp.library import Library
import retired_entries as retired


def option(**kwargs):
    data = dict(basis="drive", stroke_unit="symmetric_pair", stroke_mm=22, lost_per_jaw_mm=1,
                installed_opening_mm=104, finger_limit_kg=.1, risk=1, total_cost_minor=1000, manufacturing=2,
                installation=2, closing=dict(basis="measured bounds", evidence="bounded", unit="per_finger",
                                            low_N=20, high_N=30, min_bar=4, max_bar=6, projection_limit_mm=40))
    return data | kwargs


def request(**kwargs):
    # 1 kg, net vertical design load exactly 20 N. Worst-case whole
    # vertical load on one pair at mu=.5 gives 20 N per finger.
    duty = dict(basis="fixture", evidence="documented", factor=2, friction_min=.5,
                radial_cg_mm=0, vertical_accel_mm_s2=193.35, horizontal_accel_mm_s2=0,
                wall_limit_N=30, wall_basis="tested", min_bar=4, max_bar=6, projection_mm=40)
    return dict(duty=duty | kwargs, currency="CNY", candidates={"a": option()}, mass_upper_kg=1,
                lever_mm=50, radius_min_mm=50, finger_mass_kg=.1, opening_mm=102, side_stroke_mm=9)


def test_grip_workflow_and_tool():
    plan = plan_workflow([], Library.default(), activities=["grip-drive"])
    assert "grip-drive" in plan["topics"]
    assert "method/gripper-grip" in retired.recommended(plan["activities"])
    r = asyncio.run(retired.mcp.call_tool("cad_screen_grip_drive", dict(request=request()))).structured_content
    assert r["selected"] == "a" and r["status"] == "candidate_for_review"
    assert not any(r[k] for k in ("motion_authorized", "production_release", "purchase_authorized", "native_executed"))
    assert r["loads"]["minimum_preload_N"] == r["loads"]["minimum_wall_limit_N"] == 20
    assert r["loads"]["maximum_preload_N"] == 30
    assert r["proposals"]["a"]["minimum_mu"] == .5
    assert r["proposals"]["a"]["slip_mass_limit_kg"] == 1
    assert r["proposals"]["a"]["wall_mass_limit_kg"] is None
    assert r["proposals"]["a"]["stroke_margin_mm"] == 0


def test_two_finger_total_does_not_assume_equal_split():
    req = request()
    envelope = option()["closing"] | dict(unit="pair_sum", low_N=50, high_N=50)
    req["candidates"] = {
        "unknown": option(closing=envelope), "ok": option(closing=envelope | dict(weaker_share_min=.4)),
        "bad": option(closing=envelope | dict(weaker_share_min=.399999999))}
    r = screen_grip(GripStudy(**req))
    assert r["selected"] == "ok"
    assert "force_split" in r["proposals"]["unknown"]["missing"]
    assert set(r["proposals"]["bad"]["issues"]) == {"wall", "slip"}
    assert r["proposals"]["ok"]["per_finger_high_N"] == 30


def test_conditions_and_incomplete_data_prevent_defaulting_to_a_catalogue_point():
    data = request()
    close = option()["closing"]
    data["candidates"] = {
        "nominal": option(closing=close | dict(evidence="nominal")),
        "pressure": option(closing=close | dict(max_bar=5.99)),
        "projection": option(closing=close | dict(projection_limit_mm=39.99)),
        "trial": option(closing=close | dict(evidence="trial")),
        "unknown": option(closing=None, installed_opening_mm=None),
        "overweight": option(finger_limit_kg=.0999), "short": option(stroke_mm=21.999),
        "too_open": option(installed_opening_mm=104.1), "narrow": option(installed_opening_mm=101)}
    report = screen_grip(GripStudy(**data))
    assert not report["selected"]
    rows = report["proposals"]
    for key, issue in [("nominal", "closing_bounds"), ("pressure", "pressure_coverage"),
                       ("projection", "projection_coverage"), ("trial", "trial_force"),
                       ("unknown", "installed_opening")]:
        assert issue in rows[key]["missing"]
    assert "slip_mass_limit_kg" not in rows["nominal"]
    for key, issue in [("overweight", "finger_mass"), ("short", "side_stroke"),
                       ("too_open", "side_stroke"), ("narrow", "opening")]:
        assert issue in rows[key]["issues"]
    assert screen_grip(GripStudy(**request(wall_limit_N=None, wall_basis=None)))["missing"] == ["wall_limit"]
    assert "empty_force_window" in screen_grip(GripStudy(**request(wall_limit_N=19.999)))["issues"]


def test_lateral_normal_load_and_moments_cannot_share_friction_twice():
    r = screen_grip(GripStudy(**request(radial_cg_mm=5, horizontal_accel_mm_s2=2000)))
    loads = r["loads"]
    assert loads["lateral_N"] == 4 and loads["vertical_N"] == 20
    assert loads["overturn_Nmm"] == 20*5+4*50 and loads["torsion_Nmm"] == 20
    assert loads["vertical_per_finger_N"] == 13 and loads["tangent_per_finger_N"] == .2
    assert loads["minimum_preload_N"] == pytest.approx(2+2*math.hypot(13, .2), abs=.000003)
    assert loads["maximum_preload_N"] == 28
    assert "empty_force_window" in r["issues"]
    assert set(r["proposals"]["a"]["issues"]) == {"wall", "slip"}
    assert r["proposals"]["a"]["wall_mass_limit_kg"] == 0


def test_four_priorities_and_missing_evidence():
    data = request()
    data["candidates"] = dict(risky=option(risk=2, total_cost_minor=1),
                              dear=option(total_cost_minor=1500),
                              hard=option(manufacturing=3), fit=option(installation=1), usual=option())
    assert screen_grip(GripStudy(**data))["selected"] == "fit"
    data["candidates"]["unknown"] = option(total_cost_minor=None)
    assert not screen_grip(GripStudy(**data))["selected"]
    with pytest.raises(ValidationError):
        GripStudy(**request(share_max=.5))
    with pytest.raises(ValidationError):
        GripStudy(**request(wall_basis=None))
    with pytest.raises(ValidationError):
        GripStudy(**request(friction_min=float("nan")))
    with pytest.raises(ValidationError):
        GripStudy(**request(min_bar=6.1))
    data["candidates"]["fit"]["closing"]["weaker_share_min"] = .5
    with pytest.raises(ValidationError):
        GripStudy(**data)


def bridge_fixture(**changes):
    return dict(basis="outward flat pads", part_no="BR1", revision="B", material="AL6061",
                surface_treatment="无", open_row_radius_mm=32, stroke_upper_mm=11.2, drive_pitch_mm=10,
                drill_mm=3.4, seat_mm=6, seat_depth_mm=3.5, head_diameter_mm=5.9, head_height_mm=3.3,
                pad_pitch_mm=12, pad_bore_mm=3.4, pad_setback_mm=4, pad_head_radius_mm=3,
                wall_mm=1.5, thickness_mm=6, increment_mm=.5, clearance_mm=2, face_error_mm=.1,
                envelope_error_mm=.2, radial_limit_mm=61, mass_allowance_kg=.001) | changes


def test_inverse_bridge_grid_and_mass_through_mcp():
    data = request()
    data["candidates"] = {
        "trial": option(installed_opening_mm=None, bridge=bridge_fixture(), finger_limit_kg=.2),
        "light": option(installed_opening_mm=None, bridge=bridge_fixture()),
        "rounded": option(installed_opening_mm=None, bridge=bridge_fixture(open_row_radius_mm=31.8),
                          finger_limit_kg=.2),
    }
    r = asyncio.run(retired.mcp.call_tool("cad_screen_grip_drive", dict(request=data))).structured_content
    row = r["proposals"]["trial"]
    assert not row["issues"] and row["missing"] == ["bridge_verification"]
    assert r["selected"] is None and not r["production_release"]
    plan = row["bridge"]
    assert plan["span_window_mm"] == [23, 24] and plan["span_mm"] == 23
    assert (plan["width_mm"], plan["length_mm"]) == (21, 32)
    assert plan["trial_job"]["drawing"]["title_block"]["designer"] == "AI"
    assert plan["trial_job"]["drawing"]["sections"] == "auto"
    assert plan["trial_job"]["part"]["features"][0]["type"] == "counterbore"
    assert row["moving_per_jaw_kg"] == pytest.approx(.111887)
    assert r["proposals"]["light"]["issues"] == ["finger_mass"]
    assert "trial_job" not in r["proposals"]["light"]["bridge"]
    assert r["proposals"]["rounded"]["required_stroke_mm"] == 9.3
    with pytest.raises(ValidationError, match="derive the opening"):
        GripStudy(**(data | dict(candidates={"bad": option(bridge=bridge_fixture())})))


@pytest.mark.parametrize("changes, reason", [
    (dict(stroke_upper_mm=9.9), "travel_bounds"),
    (dict(open_row_radius_mm=26), "adjacent_bridge"),
    (dict(radial_limit_mm=60), "outer_corner"),
    (dict(drive_pitch_mm=7.49), "drive_web"),
    (dict(pad_pitch_mm=5.9), "pad_web"),
    (dict(seat_depth_mm=4.51), "seat_floor"),
    (dict(head_height_mm=3.51), "seat"),
    (dict(open_row_radius_mm=31.9, increment_mm=5), "opening_window"),
    (dict(stroke_upper_mm=51), "overtravel"),
])
def test_bridge_rejects_invalid_geometry(changes, reason):
    drive = option(installed_opening_mm=None, bridge=bridge_fixture(**changes))
    r = screen_grip(GripStudy(**(request() | dict(candidates={"bad": drive}))))
    row = r["proposals"]["bad"]
    assert reason in row["bridge"]["issues"] and "bridge_geometry" in row["issues"]
    assert "trial_job" not in row["bridge"] and r["selected"] is None

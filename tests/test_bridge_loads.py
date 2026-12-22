"""Inverse trimming and verified single-slide loads, independent of project files."""
import math
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.bridge_loads import BridgeRoot, root_loads
from cadmcp.grip_drive import GripStudy, screen_grip
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.jaw_bridge import JawBridge
from test_grip_drive import bridge_fixture, option, request


def trim(**changes):
    return dict(basis="bench", reserve_mm=.6, bearing_land_mm=3.8, head_clearance_mm=.6) | changes


def sketch(**changes):
    data = bridge_fixture(relief=trim(**changes))
    drive = option(installed_opening_mm=None, bridge=data, finger_limit_kg=.2)
    model = GripStudy(**(request() | dict(candidates={"test": drive})))
    return screen_grip(model)["proposals"]["test"]["bridge"]


def test_cut_only_outer_end_keep_row_datums():
    plan = sketch()
    assert plan["issues"] == []
    delta = plan["relief"]
    assert delta["trim_mm"] == .5 and delta["row_shift_mm"] == .25
    assert delta["original_margin_mm"] < .6 <= delta["margin_mm"]
    assert plan["length_mm"] == 31.5 and plan["installed_opening_mm"] == 102
    part = resolve_part(PartSpec(**plan["trial_job"]["part"]))
    assert part.parameters["RowShift"] == .25
    assert delta["bore_wall_mm"] >= 1.5 and delta["head_clearance_mm"] >= .6
    assert sketch(reserve_mm=.1)["relief"]["trim_mm"] == 0


@pytest.mark.parametrize("change,issue", [
    (dict(head_clearance_mm=1.001), "radial_reserve"),
    (dict(bearing_land_mm=4.001), "radial_reserve"),
    (dict(bearing_land_mm=4.501), "pad_land"),
    (dict(reserve_mm=61), "radial_reserve"),
])
def test_no_trial_when_reserve_would_cost_bearing_or_tool_clearance(change, issue):
    plan = sketch(**change)
    assert issue in plan["issues"] and "trial_job" not in plan


def loads(rating=None, rows=None, **changes):
    root = BridgeRoot(**(dict(basis="test", normal_upper_N=30, position_error_mm=.2, bearing_arm_mm=3,
                              accessory_arms_mm=(5, 30, 10), rating=rating) | changes))
    capture = SimpleNamespace(root=root, mass=SimpleNamespace(center_mm=[0, .25, 2.5]))
    grip = SimpleNamespace(bridge_capture=capture, accessory_kg=.02,
                           finger=SimpleNamespace(center_mm=[0, 0, 5], mass_kg=.03))
    model = GripStudy(**request())
    proposal = sketch()
    stock = SimpleNamespace(height_mm=10, width_mm=16)
    return root_loads(model, stock, JawBridge(**bridge_fixture(relief=trim(), drive_rows_mm=rows)), proposal, grip,
                      screen_grip(model)["loads"], {"max_normal_N": 30})


def test_moments_include_plate_shift_and_distinct_mass_centers():
    r = loads()
    assert r["status"] == "rating_required"
    assert r["sources"]["bridge"]["arms_mm"] == [.2, 11.7, 2.7]
    assert r["sources"]["pad"]["arms_mm"] == [.2, 23.2, 11.2]
    # 20 N/kg design vertical acceleration, 10 N tangential demand in Z.
    plate = sketch()["mass_upper_kg"]
    mx = 10*19.2 + 30*16.2 + 20*(plate*11.7+.03*23.2+.02*30)
    assert r["moments_Nmm"][0] == pytest.approx(mx, abs=1e-6)
    assert r["pitch_reaction_N"] == pytest.approx(mx/3, abs=1e-6)
    assert r["forces_N"][2] == pytest.approx(10+20*(plate+.03+.02), abs=1e-6)
    assert r["sources"]["contact"]["moments_Nmm"][2] == 246
    assert not r["strength_verified"] and not r["motion_authorized"]
    rating = dict(basis="fixture", forces_N=(1, 30, 20), moments_Nmm=(math.ceil(mx), 200, 300))
    assert loads(rating)["status"] == "within_box"
    failed = loads(dict(rating, forces_N=(1, 29, 20), moments_Nmm=(math.floor(mx), 200, 245)))
    assert failed["exceeded"] == ["Fy", "Mx", "Mz"]
    assert failed["status"] == "outside_rating"
    with pytest.raises(ValidationError):
        loads(dict(rating, moments_Nmm=(1, True, 2)))


@pytest.mark.parametrize("changes", [
    dict(normal_upper_N=29.999), dict(position_error_mm=.1999), dict(bearing_arm_mm=4.301)
])
def test_invalid_arm_and_contact_limits(changes):
    with pytest.raises(ValueError):
        loads(**changes)


def test_rigid_row_pair_uses_both_moment_arms():
    r = loads(rows=12, bearing_arm_mm=None)
    assert "pitch_reaction_N" not in r and not r["strength_verified"]
    sites = r["four_sites"]
    fx, fy, fz = r["forces_N"]
    mx, my, mz = r["moments_Nmm"]
    assert sites["pitch_mm"] == [10, 12]
    assert sites["opening_per_site_N"] == pytest.approx((fz+mx/6+my/5)/4, abs=2e-6)
    assert sites["shear_per_site_N"] == pytest.approx(math.hypot(fx/4+mz*6/244, fy/4+mz*5/244), abs=2e-6)
    with pytest.raises(ValueError, match="single-row"):
        loads(rows=12)
    with pytest.raises(ValueError, match="single row"):
        loads(bearing_arm_mm=None)

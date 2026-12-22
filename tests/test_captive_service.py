"""Stationary backing, a held cluster during lift, then rearward pin withdrawal."""
import math

import pytest

from cadmcp.learn.backed_pins import pin_layout
from cadmcp.learn.captive_pins import captive_layout
from cadmcp.learn.captive_service import check_lift, check_stationary_pins

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.gp import gp_Pnt


def _box(x, y, z, dx, dy, dz):
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), dx, dy, dz).Shape()


@pytest.fixture(scope="module")
def stack():
    foot = _box(-20, -15, -15, 40, 30, 15)
    board = _box(-40, -35, 0, 80, 70, 20)
    backing = _box(-45, -40, 20, 90, 80, 8)
    sites = [dict(side=side, offset_mm=0., gap_mm=0.) for side in ("+X", "-X")]
    drilled, _, pilot = pin_layout(foot, board, sites, 8, 10, 16, 2.5, 3, backing=backing)
    revised, pins, proof = captive_layout(foot, drilled, backing, pilot, 8, 11, 3, 3.2, 30, 2.5,
                                           head_bore_mm=11.4, side_margin_mm=3)
    group = dict(tapped=revised, clamped=foot, pin1=pins[0], pin2=pins[1])
    return group, backing, {"support": _box(-25, -15, 28, 50, 30, 4)}, proof


def test_clamping_and_backing_contacts_do_not_consume_removal_space(stack):
    result = check_lift(*stack, 8, 11, 31., .1)
    assert result["status"] == "clear" and result["stage"] == "complete"
    assert result["independent_pin_support_required"] and result["backing_stationary"]
    assert not result["service_verified"]
    assert result["backing_gap_mm"] == pytest.approx(1.)
    assert .999 < result["min_gap_lower_mm"] <= 1.
    assert result["clearance_margin_lower_mm"] == pytest.approx(.9, abs=2e-6)
    assert result["witness"]["obstacle"] == "backing" and result["witness"]["section"] == "head"


def test_positive_head_overlap_or_too_little_clearance_blocks_withdrawal(stack):
    for lift in (29.8, 30., 30.05):
        result = check_lift(*stack, 8, 11, lift, .1)
        assert (result["status"], result["stage"]) == ("blocked", "extraction")
        witness = result["witness"]
        assert (witness["moving"], witness["section"], witness["obstacle"]) == ("pin1", "head", "backing")
        assert witness["overlap_mm3"] == pytest.approx(math.pi*5.5**2*max(30-lift, 0), abs=1e-6)
        assert result["backing_gap_mm"] == pytest.approx(lift-30.)


def test_lift_uses_the_whole_segment_and_never_accepts_exhausted_budget(stack):
    group, backing, _, proof = stack
    clamp = {"fixture": _box(-1, -1, -20, 2, 2, 2)}
    for budget, status in [(0, "unresolved"), (8, "blocked")]:
        result = check_lift(group, backing, clamp, proof, 8, 11, 60., .1, budget=budget)
        assert result["status"] == status and result["stage"] == "lift"
        assert result["lift_check"]["waypoints_clear"]
        assert result["witness"]["obstacle"] == "fixture" and result["witness"]["segment"] == 0
        if not budget:
            assert result["reason"] == "budget"
        else:
            assert result["witness"]["overlap_mm3"] > 0
    result = check_lift(*stack, 8, 11, 29.8, .1, budget=0)
    assert (result["status"], result["reason"], result["stage"]) == ("unresolved", "budget", "extraction")


@pytest.mark.parametrize("installed", [False, True])
def test_pin_forward_stop_can_hit_a_screw_or_a_fixed_lip_at_full_lift(stack, installed):
    group, backing, fixed, proof = stack
    # Nominal pin tip is at -10. The extra 0.2 mm towards the stop matters.
    if installed:
        group = dict(group, screw1=_box(23, -1, -10.17, 2, 2, .03))
    else:
        fixed = dict(fixed, lip=_box(23, -1, -41.17, 2, 2, .03))
    result = check_lift(group, backing, fixed, proof, 8, 11, 31., .05)
    assert (result["status"], result["stage"]) == ("blocked", "extraction")
    assert result["witness"]["obstacle"] == ("screw1" if installed else "lip")
    assert result["witness"]["section"] == "shaft" and result["witness"]["overlap_mm3"] > 0


def test_empty_registration_cannot_prove_clearance_and_backing_rejects_intrusion(stack):
    group, backing, fixed, proof = stack
    result = check_lift(group, backing, {}, proof, 8, 11, 31., .1)
    assert (result["status"], result["reason"]) == ("unresolved", "no_fixed_obstacles")
    bad = _box(-1, -1, 19.9, 2, 2, 1)
    for moving, obstacles in [(dict(group, screw1=bad), fixed), (group, {"support": bad})]:
        result = check_lift(moving, backing, obstacles, proof, 8, 11, 31., .1)
        assert (result["status"], result["stage"]) == ("blocked", "lift")
        assert result["witness"]["overlap_mm3"] > 0


def test_do_not_reuse_another_pins_sweep_or_ignore_missing_pins(stack):
    group, backing, fixed, proof = stack
    for other in [dict(group, pin1=group["pin2"]), dict(group, pin3=group["pin1"]),
                  {k: v for k, v in group.items() if k != "pin2"}]:
        with pytest.raises(ValueError, match="installed"):
            check_lift(other, backing, fixed, proof, 8, 11, 31., .1)
    shortened = dict(proof["sites"][0], head_sweep_z_mm=[16.8, 49.])
    with pytest.raises(ValueError, match="withdrawal limits"):
        check_lift(group, backing, fixed, dict(proof, sites=[shortened, proof["sites"][1]]), 8, 11, 31., .1)


def test_stationary_pins_require_independent_retention_and_leave_in_two_stages(stack):
    result = check_stationary_pins(*stack, 8, 11, 31., .1)
    assert result["status"] == "clear" and result["pins_stationary"] and result["backing_stationary"]
    assert result["independent_pin_restraint_required"] and not result["pickup_verified"]
    assert result["leave_clamped_mm"] == 10. and result["leave_tapped_mm"] == 30.
    assert result["backing_gap_mm"] == 31. and result["end_gap_mm"] == 1.
    assert result["witness"]["moving"] == "tapped" and result["witness"]["section"] == "tip"
    assert len(result["sites"]) == 2
    for row in result["sites"]:
        assert row["backing_area_mm2"] == pytest.approx(math.pi*5.5**2)
        assert row["end_gap_mm"] == 1.
    for lift in (10., 29.8, 30., 30.05):
        failed = check_stationary_pins(*stack, 8, 11, lift, .1)
        assert (failed["status"], failed["stage"]) == ("blocked", "separation")
        assert failed["end_gap_mm"] == pytest.approx(lift-30.)
    assert check_stationary_pins(*stack, 8, 11, 30.1, .1)["status"] == "unresolved"


def test_stationary_pin_does_not_float_or_ride_with_the_rising_group(stack):
    group, backing, fixed, proof = stack
    # A pin carried up with the assembly crosses this lip, a retained pin does not.
    fixture = dict(fixed, lip=_box(23, -1, -25., 2, 2, .5))
    assert check_lift(group, backing, fixture, proof, 8, 11, 31., .05)["status"] == "blocked"
    assert check_stationary_pins(group, backing, fixture, proof, 8, 11, 31., .05)["status"] == "clear"
    # This test screw lies in the extra forward stroke of an unrestrained pin.
    member = dict(group, screw1=_box(23, -1, -10.17, 2, 2, .03))
    assert check_stationary_pins(member, backing, fixed, proof, 8, 11, 31., .05)["status"] == "clear"
    # A close neighbour that stays with the foot must clear the relative path.
    member["screw1"] = _box(23, -1, -10.02, 2, 2, .01)
    result = check_stationary_pins(member, backing, fixed, proof, 8, 11, 31., .05)
    assert result["status"] == "blocked" and result["stage"] == "separation"
    assert result["witness"]["moving"] == "screw1" and result["witness"]["obstacle"] == "pin1"


def test_stationary_pin_must_still_be_supported_and_clear_static_objects(stack):
    group, backing, fixed, proof = stack
    shorter = _box(-45, -40, 20, 74, 80, 8)
    with pytest.raises(ValueError, match="incomplete backing bearing"):
        check_stationary_pins(group, shorter, fixed, proof, 8, 11, 31., .1)
    fixture = dict(fixed, lip=_box(23, -1, -10.02, 2, 2, .01))
    result = check_stationary_pins(group, backing, fixture, proof, 8, 11, 31., .05)
    assert result["status"] == "blocked" and result["witness"]["section"] == "installed"
    assert check_stationary_pins(group, backing, {}, proof, 8, 11, 31., .1)["status"] == "unresolved"

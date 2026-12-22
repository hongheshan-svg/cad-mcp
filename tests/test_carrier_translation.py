import math

import pytest

from cadmcp.carrier_translation import BoltFit, _Zone, _solve, joint_translation
from cadmcp.locator_envelope import LocatorEnvelope, locator_pair


def trial(trans=.006, count=2, **changes):
    limits = LocatorEnvelope(pin_max_mm=3.99, round_min_mm=4, slot_width_min_mm=4,
                             pitch_error_mm=.1, transverse_error_mm=trans, slot_span_loss_mm=.02)
    # Vertical slot to verify that returned translations are in assembly XY.
    rows = [dict(kind="round", pin_mm=[0, 0], center_mm=[0, 0]),
            dict(kind="slot", pin_mm=[0, 40], end_centers_mm=[[0, 39.5], [0, 40.5]])]
    bolts = [dict(center_mm=[i, 10], exit_mm=[i, 10], shoulder_mm=[i, 10],
                  clearance_diameter_mm=5.5, seat_diameter_mm=10) for i in range(count)]
    data = dict(basis="hypothetical test", shank_max_mm=5, head_max_mm=8.5,
                bore_diameter_loss_mm=0, seat_diameter_loss_mm=0,
                shank_position_error_mm=.1, head_position_error_mm=.1)
    return joint_translation(locator_pair(rows, limits), bolts, limits, BoltFit(**(data | changes)))


def test_pairwise_overlap_is_insufficient():
    zones = [_Zone(str(i), 1.1*complex(math.cos(a), math.sin(a)), 1)
             for i, a in enumerate([0, math.tau/3, 2*math.tau/3])]
    assert all(_solve(zones[:i]+zones[i+1:], 1)["status"] == "positive" for i in range(3))
    assert _solve(zones, 1)["reserve_mm"] == pytest.approx(-.1)


def test_slot_end_tangency_and_offset():
    r = _solve([_Zone("round", 0j, 1), _Zone("slot", 3, 1, 1)], 1)
    assert r["status"] == "boundary" and r["shift_xy_mm"] is None
    assert _solve([_Zone("a", 0, 1), _Zone("b", 1, 1)], 1)["reserve_mm"] == pytest.approx(.5)


def test_fixed_vs_individually_adjusted():
    r = trial()
    assert not r["production_release"]
    assert r["adjustable_reserve_mm"] == pytest.approx(.002)
    assert r["fixed"]["reserve_mm"] == pytest.approx(-.001)
    assert r["fixed"]["shift_xy_mm"] is None
    for case in r["corners"]:
        assert case["shift_xy_mm"][0] == pytest.approx(-case["error_mm"][1]/2)
    assert trial(.004)["fixed"]["reserve_mm"] == pytest.approx(.001)
    assert len(trial(0)["corners"]) == 2


@pytest.mark.parametrize("key,value,label", [
    ("shank_position_error_mm", .2495, "shank"), ("head_position_error_mm", .7495, "head"),
    ("seat_diameter_loss_mm", 1.299, "head"), ("bore_diameter_loss_mm", .299, "shank")])
def test_screw_can_prevent_translation(key, value, label):
    r = trial(**{key: value})
    assert r["adjustable_reserve_mm"] == pytest.approx(-.00025)
    for case in r["corners"]:
        assert case["shift_xy_mm"] is None
        assert {f"{label}[0]", f"{label}[1]"} <= set(case["limiting"])


def test_invalid_and_impossible_fits():
    assert trial(shank_position_error_mm=.249)["adjustable_status"] == "boundary"
    assert trial(head_max_mm=11)["adjustable_status"] == "not_guaranteed"
    with pytest.raises(ValueError, match="head"):
        trial(head_max_mm=4)
    with pytest.raises(ValueError, match="registered screws"):
        trial(count=17)

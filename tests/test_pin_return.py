"""A positive counterexample and a guaranteed distance use different evidence."""
import json

import pytest

pytest.importorskip("OCP")

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.pin_return import inspect_pin_return
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_pair import _common, _mounted


def product():
    return _box(-1, 0, -2, 2, -1, 1)


def pin(x=3., y=0., z=-5., length=6.):
    return _cylinder((x, y, z), (1., 0., 0.), .4, 0., length)


def inspect(pins=None, **changes):
    data = dict(product=product(), opened={"P": pin()} if pins is None else pins, pitch_mm=10.,
                count=1, retract_mm=5., pin_error_mm=.1, running_gap_mm=.2)
    return inspect_pin_return(**(data | changes))


def test_closed_interval_clearance_and_replay_positive_volume():
    pair = {"L": pin(y=-1), "R": pin(y=1)}
    result = inspect(pair)
    assert result["status"] == "collision" and result["opened_bound"]
    lower = result["clearance_lower_mm"]
    assert 2.69999 < lower < 2.7
    assert 3 < result["collision_upper_mm"] < 3.005
    hit, = result["witnesses"]
    assert hit["piece"] == 1 and hit["travel_mm"] == pytest.approx(5)
    assert hit["product_delta_z_mm"] == pytest.approx(-5)
    assert -hit["pin_delta_x_mm"] == hit["return_mm"] == result["collision_upper_mm"]
    target = _mounted(product(), translate(0., 0., hit["product_delta_z_mm"])[:3])
    for name, body in pair.items():
        moved = _mounted(body, translate(-hit["return_mm"], 0., 0.)[:3])
        assert _common(moved, target) == pytest.approx(hit["overlap_mm3"][name])
        assert hit["overlap_mm3"][name] == pytest.approx(hit["reverse_overlap_mm3"][name])
        assert hit["overlap_mm3"][name] > 0
    assert not result["mechanical_verified"] and not result["safe_return_verified"]
    assert not result["production_release"] and not result["motion_authorized"]
    json.dumps(result, allow_nan=False)


def test_tail_at_third_pitch_changes_bound_and_witness():
    pair = {"far": pin(x=1, y=5), "tail": pin(z=-25)}
    first_two = inspect(pair, count=2)
    assert first_two["clearance_lower_mm"] == 5 and not first_two["witnesses"]
    result = inspect(pair, count=3)
    assert result["clearance_lower_mm"] < 2.7
    hit, = result["witnesses"]
    assert hit["piece"] == 3 and hit["product_delta_z_mm"] == pytest.approx(-25)
    assert set(hit["overlap_mm3"]) == {"tail"}


def test_thin_pin_can_pass_through_before_its_end_pose():
    pins = {"thin": pin(length=.5)}
    closed = _mounted(pins["thin"], translate(-5., 0., 0.)[:3])
    assert not _common(closed, _mounted(product(), translate(0., 0., -5.)[:3]))
    assert 3 < inspect(pins)["collision_upper_mm"] < 3.005


def test_near_miss_never_upgrades_box_lower_bound_or_authorizes():
    # A near miss in Y keeps the product within the tolerance-expanded sweep.
    result = inspect({"side": pin(y=2.5)})
    assert result["status"] == "unresolved" and not result["witnesses"]
    assert 2.69999 < result["clearance_lower_mm"] < 2.7
    assert result["collision_upper_mm"] is None and not result["safe_return_verified"]


def test_tolerance_consumes_initial_clearance_and_opened_interference_is_zero():
    limited = inspect(pin_error_mm=2.8)
    assert not limited["opened_bound"] and limited["clearance_lower_mm"] == 0
    assert limited["collision_upper_mm"] > 3
    hit = inspect({"bad": pin(x=-.3)})
    assert hit["collision_upper_mm"] == 0 and not hit["opened_bound"]


@pytest.mark.parametrize("change", [dict(count=True), dict(count=0), dict(count=65), dict(pitch_mm=0),
    dict(pin_error_mm=-1), dict(running_gap_mm=float("nan")), dict(retract_mm=float("inf")),
    dict(pins={}), dict(pins={"": pin()})])
def test_bad_input_rejected(change):
    with pytest.raises(ValueError):
        inspect(**change)

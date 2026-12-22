import json
import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.slot_travel import common_slot_travel


def test_plate_probes_use_plate_direction_and_all_violated_slots():
    from cadmcp.calc import run

    slots = [_slot(-1), _slot(2), _slot(1.95), _slot(pitch=20)]
    report = run("slot_travel", dict(slots=slots, plate_probe_margin_mm=.1))
    probes = report["result"]["plate_probes"]
    assert [p["plate_shift_mm"] for p in probes] == pytest.approx([0, -3.2, 4.2, -3.4, 4.4])
    assert [p["expected_hit_slots"] for p in probes] == [[], [], [], [1, 2], [0]]
    assert "虚拟" in report["warnings"][0]
    assert "plate_probes" not in run("slot_travel", dict(slots=slots))["result"]


@pytest.mark.parametrize("margin", [0, -1, 5.3, True, None, math.inf, 1e-20])
def test_plate_probes_need_distinct_offsets(margin):
    from cadmcp.calc import run
    from cadmcp.errors import CadError

    with pytest.raises(CadError):
        run("slot_travel", dict(slots=[_slot()], plate_probe_margin_mm=margin))


def test_plate_probes_require_installed_fit():
    from cadmcp.slot_travel import plate_travel_probes

    with pytest.raises(ValueError, match="installed"):
        plate_travel_probes([_slot(6)], .1)


def _slot(axial=0, transverse=0, *, width=6.6, diameter=6, pitch=10):
    return dict(width_mm=width, center_distance_mm=pitch, rod_diameter_mm=diameter,
                axial_offset_mm=axial, transverse_offset_mm=transverse)


def test_four_m5_slots_with_nominal_centered_rods():
    # Fictional pattern fixture. The 22.5 mm finished length includes the 5.5 mm width.
    part = resolve_part(PartSpec(
        name="SlidePlate", part_no="Test", title="滑移底板", material="S45C",
        base={"type": "extrude", "profile": {"shape": "rect", "width": 128, "height": 76,
                                             "center": [64, 0]}, "thickness": 16},
        features=[{"feature": "hole", "name": "AdjustSlots", "face": "top", "type": "slot",
                   "size": "M5", "slot_length": 17,
                   "pattern": {"kind": "grid", "origin": [29, -21], "nx": 2, "ny": 2, "dx": 46, "dy": 42}}],
    ))
    group, = part.holes
    assert {inst.uv for inst in group.instances} == {(29, -21), (29, 21), (75, -21), (75, 21)}
    # A resolved slot stores its width as nominal. The separate mating rod is assumed Ø5.
    slots = [_slot(width=group.slot["width"], pitch=group.slot["length"], diameter=5)
             for _ in group.instances]
    result = common_slot_travel(slots)
    assert result["geometry_only"] and result["zero_feasible"]
    assert result["interval_mm"] == [-8.75, 8.75] and result["span_mm"] == 17.5
    assert result["lower_limit_slots"] == result["upper_limit_slots"] == [0, 1, 2, 3]
    assert all(row["half_straight_mm"] == 8.5 and row["arc_allowance_mm"] == .25 for row in result["slots"])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("transverse", [.18, -.18])
def test_signed_initial_offsets_and_limits_from_different_slots(transverse):
    # With 0.3 mm radial clearance, 0.18 mm transverse error leaves 0.24 mm in the arc.
    result = common_slot_travel([_slot(-1, transverse), _slot(2), _slot(pitch=12)])
    assert result["slots"][0]["arc_allowance_mm"] == .24
    assert result["slots"][0]["interval_mm"] == [-4.24, 6.24]
    assert result["interval_mm"] == [-4.24, 3.3]
    assert result["span_mm"] == 7.54
    assert result["lower_limit_slots"] == [0]
    assert result["upper_limit_slots"] == [1]


def test_tangent_to_side_walls_has_no_arc_allowance():
    result = common_slot_travel([_slot(transverse=.3), _slot(transverse=-.3), _slot(diameter=6.6)])
    assert result["interval_mm"] == [-5, 5]
    assert all(row["arc_allowance_mm"] == 0 for row in result["slots"])


@pytest.mark.parametrize(("slot", "reason"), [
    (_slot(diameter=6.61), "rod_too_large"),
    (_slot(transverse=math.nextafter(.3, 1)), "transverse_offset"),
    (_slot(transverse=-.31), "transverse_offset"),
])
def test_one_infeasible_slot_rejects_entire_group(slot, reason):
    result = common_slot_travel([_slot(), slot, _slot(1)])
    assert result["interval_mm"] is None and result["span_mm"] == 0 and not result["zero_feasible"]
    assert result["reason"] == "slot_infeasible"
    assert result["slots"][1]["reason"] == reason
    assert result["slots"][2]["interval_mm"] == [-6.3, 4.3]


def test_disjoint_single_point_and_shifted_intersection_are_distinct():
    gap = common_slot_travel([_slot(-5.31), _slot(5.3)])
    assert gap["interval_mm"] is None and gap["reason"] == "disjoint_intervals"
    touch = common_slot_travel([_slot(-5.3), _slot(5.3)])
    assert touch["interval_mm"] == [0, 0] and touch["span_mm"] == 0 and touch["zero_feasible"]
    shifted = common_slot_travel([_slot(-6), _slot(-5)])
    assert shifted["interval_mm"] == [.7, 10.3] and not shifted["zero_feasible"]


@pytest.mark.parametrize("slots", [
    [], None, {}, [None], [{}], [_slot(), {}], [_slot(width=0)], [_slot(pitch=-1)], [_slot(pitch=0)],
    [_slot(diameter=-1)], [_slot(diameter=True)], [_slot(width="6.6")], [_slot(axial=None)],
    [_slot(transverse=math.nan)], [_slot(axial=-math.inf)], [_slot(diameter=math.inf)],
    [_slot(width=1e308, pitch=1e308)], [_slot(width=10**400)],
])
def test_invalid_or_unrepresentable_input(slots):
    with pytest.raises(ValueError):
        common_slot_travel(slots)

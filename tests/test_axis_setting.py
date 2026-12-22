from copy import deepcopy

import pytest
from pydantic import ValidationError

from cadmcp.axis_setting import AxisSetting, plan_axis_setting
from cadmcp.gateway import server


def station():
    axis = dict(basis="fixture", axis="X", extends_toward="-", rail_mm=[-10, 55],
                carriage_mm=[-4, 4], retracted_tip_mm=60, mating_face_mm=20, projection_mm=10,
                stroke_mm=55, required_offsets_mm=[0, 50],
                stops=[dict(name="s", toward="-", basis="pad", fixed_face_mm=0, moving_face_mm=0)])
    budget = dict(basis="trial", guide_error_mm=.1, guide_reserve_mm=.2, drive_error_mm=.2,
                  retract_reserve_mm=.5, extend_reserve_mm=.5, stop_errors_mm={"s": .1})
    return dict(drive=axis, budget=budget, projection_range_mm=[9, 14], setback_range_mm=[-2, 4],
                operating_gap_mm=.3, overrun_mm=.2, max_excursion_mm=2)


def request():
    return dict(basis="trial", stations={"first": station()}, projections_mm=[10, 11, 12, 13],
                setbacks_mm=[0, .5, 1, 1.5, 2])


def test_two_settings_and_read_only_gateway():
    q = request()
    original = deepcopy(q)
    r = server.cad_plan_axis_setting(AxisSetting.model_validate(q))
    assert r["ok"] and q == original and r["status"] == "hold"
    assert not any(r[k] for k in ("production_release", "motion_authorized", "purchase_authorized"))
    assert all(r[key]["trial"] is None for key in ["saved", "rod_only", "stop_only"])
    assert r["saved"]["closest_rejected"]["stations"]["first"]["failures"] == ["operating_gap", "drive_high"]
    a = r["paired"]
    assert (a["evaluated"], a["feasible"]) == (20, 8)
    b = a["trial"]
    assert (b["projection_mm"], b["setback_mm"], b["worst_margin_mm"]) == (12, 1, .6)
    row = b["stations"]["first"]
    assert row["extension_range_mm"] == [2, 53.3]
    assert row["latest_contact_mm"] == -1.1 and row["worst_stop_mm"] == -1.3
    assert row["early_gap_mm"] == .9 and row["margins_mm"]["drive_low"] == 1


def test_opposite_orientation_and_intersection():
    q = request()
    reverse = station()
    axis = reverse["drive"]
    axis.update(axis="Z", extends_toward="+", retracted_tip_mm=-60, mating_face_mm=-20,
                required_offsets_mm=[-50, 0], rail_mm=[-55, 10])
    axis["stops"][0].update(toward="+", fixed_face_mm=1, moving_face_mm=1)
    q["stations"]["reverse"] = reverse
    b = plan_axis_setting(q)["paired"]["trial"]
    rows = b["stations"]
    assert rows["reverse"]["fixed_face_mm"] == 2 and rows["reverse"]["earliest_contact_mm"] == .9
    assert rows["reverse"]["extension_range_mm"] == rows["first"]["extension_range_mm"]
    assert plan_axis_setting(q)["continuous"]["projection_range_at_minimum_mm"] == [10.7, 13.6]
    reverse["projection_range_mm"] = [9, 11]
    q["stations"]["first"]["projection_range_mm"] = [12, 14]
    assert plan_axis_setting(q)["paired"]["feasible"] == 0
    assert plan_axis_setting(q)["continuous"]["projection_shortfall_mm"] == 1
    for name, row in q["stations"].items():
        assert plan_axis_setting(dict(q, stations={name: row}))["paired"]["feasible"] > 0


def test_late_stop_can_fail_even_when_working_clearance_and_drive_pass():
    q = request()
    q.update(projections_mm=[11], setbacks_mm=[1])
    s = q["stations"]["first"]
    s["drive"]["rail_mm"][0] = -5.5
    a = plan_axis_setting(q)["paired"]["closest_rejected"]
    assert a["stations"]["first"]["failures"] == ["guide_low"]
    assert a["worst_margin_mm"] == -.1
    s["drive"]["rail_mm"][0] = -5.6
    assert plan_axis_setting(q)["paired"]["trial"]["worst_margin_mm"] == 0
    s["drive"]["stops"][0]["fixed_face_mm"] = -.00000001
    assert plan_axis_setting(q)["paired"]["trial"] is None


def test_stop_on_retract_side_with_nonzero_target_and_signed_adjustment():
    q = request()
    q.update(projections_mm=[12], setbacks_mm=[-.5])
    s = q["stations"]["first"]
    s["drive"]["stops"][0].update(toward="+", fixed_face_mm=51.2)
    row = plan_axis_setting(q)["paired"]["closest_rejected"]["stations"]["first"]
    assert row["failures"] == ["guide_high"] and row["early_gap_mm"] == .6
    assert row["worst_stop_mm"] == 51 and row["extension_range_mm"] == [1, 52]


@pytest.mark.parametrize("change", [
    lambda s: s["drive"].update(stops=[]),
    lambda s: s["drive"].update(required_offsets_mm=[1, 50]),
    lambda s: s["budget"].update(stop_errors_mm={"x": 0}),
    lambda s: s.update(projection_range_mm=[12, 11]),
    lambda s: s.update(setback_range_mm=[2, -1]),
    lambda s: s.update(overrun_mm=-.1),
])
def test_invalid_station(change):
    q = request()
    change(q["stations"]["first"])
    with pytest.raises(ValidationError):
        plan_axis_setting(q)


def test_duplicate_values_and_bounded_search():
    with pytest.raises(ValidationError, match="duplicate"):
        plan_axis_setting(dict(request(), projections_mm=[1, 1]))
    with pytest.raises(ValidationError, match="too many"):
        plan_axis_setting(dict(request(), stations={str(i): station() for i in range(3)},
                               projections_mm=list(range(64)), setbacks_mm=list(range(64))))


def test_coarse_grid_is_distinct_from_insufficient_stroke():
    q = dict(request(), projections_mm=[10, 14], setbacks_mm=[0, 2])
    r = plan_axis_setting(q)
    assert not r["paired"]["trial"]
    assert r["continuous"]["minimum_setback_mm"] == .4
    assert r["continuous"]["projection_range_at_minimum_mm"] == [10.7, 13.6]
    q["stations"]["first"]["budget"].update(retract_reserve_mm=2, extend_reserve_mm=2)
    c = plan_axis_setting(q)["continuous"]
    assert not c["feasible"] and c["projection_shortfall_mm"] == .1
    assert c["stations"]["first"]["stroke_shortfall_mm"] == .1


def test_station_with_tighter_gap_can_exhaust_another_stop():
    q = request()
    q["stations"]["other"] = dict(station(), operating_gap_mm=1.7, max_excursion_mm=3)
    c = plan_axis_setting(q)["continuous"]
    assert c["minimum_setback_mm"] == 1.8 and not c["feasible"]
    assert c["projection_range_at_minimum_mm"] is None
    assert c["stations"]["first"]["non_projection_failures"] == ["excursion"]

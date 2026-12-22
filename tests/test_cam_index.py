import math

import anyio
import pytest

from cadmcp.cam_index import CamIndex, plan_cam_index
from cadmcp.gateway.server import init
from test_index_cycle import option, run
from test_rotary_drive import data, state


def speed(low, high, code="interval"):
    return dict(code=code, low_rpm=low, high_rpm=high)


def request(**changes):
    return dict(dict(basis="test", evidence="trial", mode="continuous_one_index_per_rev", stations=4,
                     drive_angle_deg=120., law="cycloidal", minimum_dwell_ms=800, max_cycle_ms=2000,
                     speeds=[speed(30, 50)], load=data(gravity_m_s2=[0, 0, -10]),
                     additional_inertia_kg_m2=0., other_abs_Nm=0., output=option()), **changes)


def check(**changes):
    return plan_cam_index(CamIndex(**request(**changes)))


def test_mcp_uses_slow_cycle_and_fast_dwell_without_rounding(svc):
    api = init(svc)

    async def call():
        r = await api.call_tool("cad_plan_cam_index", {"request": request()})
        return r.structured_content

    result = anyio.run(call)
    assert result["status"] == "review_only" and not result["production_release"]
    assert result["feasible_codes"] == ["interval"]
    row, = result["speeds"]
    assert row["cycle_ms"] == [1200, 2000]
    assert row["move_ms"] == pytest.approx([400, 2000/3])
    assert row["dwell_ms"] == pytest.approx([800, 4000/3])
    assert row["fast_demand"] == run(cycle_ms=1200, minimum_dwell_ms=800)["initial"]
    bad = check(speeds=[speed(29.999999, 50.000001)])
    assert bad["speeds"][0]["failures"] == ["max_cycle_ms", "minimum_dwell_ms"]
    assert bad["status"] == "conflict" and not bad["feasible_codes"]


def test_drive_angle_is_input_fraction_and_station_count_sets_output_travel():
    row = check(stations=6, drive_angle_deg=90, minimum_dwell_ms=0)["speeds"][0]
    assert row["move_ms"] == [300, 500]
    assert row["fast_demand"]["speed_rad_s"] == pytest.approx(2*math.tau/6/.3)
    assert row["fast_demand"]["peak_Nm"] == pytest.approx(.024*math.tau**2/6/.3**2)


def test_no_inferred_timing_and_no_candidate_with_incomplete_evidence():
    empty = plan_cam_index(CamIndex(basis="order", evidence="documented"))
    assert not empty["speeds"] and "drive_angle_deg" in empty["pending"]
    assert not check(mode="other")["speeds"]
    for change in [dict(law="other"), dict(law="unknown"), dict(additional_inertia_kg_m2=None),
                   dict(other_abs_Nm=None), dict(stations=None), dict(load=None)]:
        result = check(**change)
        assert result["speeds"][0]["fast_demand"] is None
        assert result["status"] == "incomplete" and not result["feasible_codes"]
    for change in [dict(output=None), dict(identity_issues=["model mismatch"]), dict(minimum_dwell_ms=None)]:
        result = check(**change)
        assert result["speeds"][0]["fast_demand"] is not None
        assert result["pending"] and not result["feasible_codes"]


def test_only_high_end_exceeds_peak():
    result = check(output=option(peak_Nm=1., rms_Nm=.9, holding_Nm=.8),
                   speeds=[speed(30, 30, "fixed"), speed(30, 50)])
    assert result["feasible_codes"] == ["fixed"]
    assert result["speeds"][1]["failures"] == ["peak_Nm"]


@pytest.mark.parametrize("change", [dict(drive_angle_deg=360), dict(stations=1), dict(drive_angle_deg=0),
    dict(load=data(states=[state()])), dict(speeds=[speed(2, 1)]), dict(speeds=[speed(0, 1)]),
    dict(speeds=[speed(1, 2, "A"), speed(2, 2, "a ")])])
def test_invalid_cam_inputs(change):
    with pytest.raises(ValueError):
        check(**change)


def pattern_input():
    from test_rotary_drive import member

    parts = []
    for i in range(4):
        p = member(str(i))
        c, s = round(math.cos(i*math.pi/2)), round(math.sin(i*math.pi/2))
        p["assembly_from_part_mm"] = [[1,0,0,15], [0,c,-s,20+c*5], [0,s,c,30+s*5], [0,0,0,1]]
        parts.append(p)
    names = [p["instance"] for p in parts]
    return dict(load=data(axis=[1,0,0], origin_mm=[10,20,30], moving_instances=names, parts=parts),
                pattern=dict(instances=names, direction=1, position_tolerance_mm=.001, orientation_tolerance_rad=.001))


def test_pattern_about_offset_horizontal_axis():
    req = pattern_input()
    r = check(**req)
    assert r["pattern"]["passed"] and r["pattern"]["radius_mm"] == 5
    req["pattern"]["direction"] = -1
    r = check(**req)
    assert not r["feasible_codes"] and "station_pattern" in r["pending"]
    assert r["pattern"]["rows"][1]["failures"] == ["position", "orientation"]
    assert r["pattern"]["rows"][2]["failures"] == []


@pytest.mark.parametrize("issue", ["orientation", "position", "different_carrier"])
def test_carrier_failures_block_trial(issue):
    req = pattern_input()
    part = req["load"]["parts"][1]
    pose = part["assembly_from_part_mm"]
    if issue == "orientation":
        pose[1][:3], pose[2][:3] = [0,1,0], [0,0,1]
    elif issue == "position":
        pose[0][3] += .1
    else:
        part["referenced_sha256"] = part["frame"]["sha256"] = "b"*64
    result = check(**req)
    assert result["pattern"]["rows"][1]["failures"] == [issue]
    assert not result["feasible_codes"]


def test_pattern_needs_unique_markers_and_nonzero_radius():
    req = pattern_input()
    with pytest.raises(ValueError, match="one moving carrier"):
        check(**req, stations=3)
    req["pattern"]["instances"] = ["0", "1", "2", "2"]
    with pytest.raises(ValueError, match="distinct station"):
        check(**req)
    req = pattern_input()
    req["pattern"]["position_tolerance_mm"] = 6
    assert check(**req)["pattern"]["issues"] == ["indistinguishable_station_origins"]

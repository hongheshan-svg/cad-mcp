import math

import pytest
from pydantic import ValidationError

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.switch_plate import SwitchPlate, plan_switch_plate


def request(**updates):
    states = [dict(name=k, travel_mm=v) for k, v in
              [("open", (1.76, 1.84)), ("empty", (-.03, .03)), ("loaded", (.38, .62))]]
    data = dict(part_no="BENCH-01", revision="01", material="AL6061", treatment="trial",
                basis="symmetric test only", states=states, peak_travel_mm=1.9,
                guaranteed_on_mm=2, guaranteed_off_mm=2.15, min_gap_mm=.3,
                setting_error_mm=.03, setting_step_mm=.05, plate_face_mm=10, projection_mm=(5, 8),
                switch=dict(body_max_mm=8, bore_mm=8.5, bore_error_mm=.1, bearing_diameter_mm=12,
                            tool_diameter_mm=20),
                fixing=dict(body_max_mm=5, bore_mm=5.5, bore_error_mm=.1, bearing_diameter_mm=10,
                            tool_diameter_mm=14),
                fixing_pitch_mm=68, axis_error_mm=.3, min_pitch_mm=22, target_mm=(40, 16),
                sensing_radius_mm=6, thickness_mm=6, stock_limit_mm=(90, 25),
                radial_clearance_mm=.15, tool_gap_mm=1, web_mm=4, layout_step_mm=2)
    return SwitchPlate(**(data | updates))


def test_three_states_sorted_and_entire_uncertainty_box():
    q = request()
    r = plan_switch_plate(q)
    assert not r["issues"] and r["rules"]["passed"]
    assert not any(r[k] for k in ("motion_authorized", "production_release", "purchase_authorized",
                                  "fault_tolerant", "sensor_verified", "installation_verified"))
    assert [s["target_code"] for s in r["states"]] == ["00", "10", "11"]
    assert r["states"][1]["single_fault_aliases"] == [
        dict(channel=1, stuck_at=0, appears_as="empty"), dict(channel=2, stuck_at=1, appears_as="open")]
    for state in r["states"]:
        for bit, (low, high) in zip(state["target_code"], state["gaps_mm"], strict=True):
            assert low >= q.min_gap_mm
            assert (high <= q.guaranteed_on_mm if bit == "1" else low >= q.guaranteed_off_mm)
    first, second = r["channels"]
    assert (first["low_mm"], first["high_mm"], first["setting_mm"]) == (2.23, 2.35, 2.3)
    assert first["minimum_gap_mm"] == .37 and first["projection_mm"] == 7.7
    assert second["setting_mm"] == 3.25
    assert r["layout"]["switch_x_mm"] == [-12, 12] and r["layout"]["target_required_mm"] == [36.6, 12.6]
    assert r["trial"]["drawing"]["title_block"]["designer"] == "AI"
    assert resolve_part(PartSpec(**r["trial"]["part"])).part_no == q.part_no


@pytest.mark.parametrize("override,issue", [
    (dict(peak_travel_mm=2.2), "no_setting_window"),
    (dict(guaranteed_off_mm=2.4), "no_setting_window"),
    (dict(setting_step_mm=.5), "no_grid_point"),
    (dict(projection_mm=(2, 4)), "no_setting_window"),
    (dict(fixing_pitch_mm=54), "fixing_pitch"),
    (dict(target_mm=(36.599, 20)), "target_coverage"),
    (dict(stock_limit_mm=(84, 21.99)), "stock_limit"),
    (dict(axis_error_mm=2), "switch_bearing"),
    (dict(radial_clearance_mm=.201), "fixing_fit"),
])
def test_hold_before_drawing(override, issue):
    result = plan_switch_plate(request(**override))
    assert issue in result["issues"] and result["trial"] is None


def test_exact_endpoint_discrete_setting_and_no_identity_inference():
    q = request(states=[dict(name="A", travel_mm=(0, .12)), dict(name="B", travel_mm=(.33, .42))])
    a = plan_switch_plate(q)
    assert a["channels"][0]["width_mm"] == 0 and a["channels"][0]["setting_mm"] == 2.3
    assert a["layout"]["switch_x_mm"] == [0] and a["trial"]
    q.states[1].travel_mm = q.states[0].travel_mm
    b = plan_switch_plate(q)
    assert "state_overlap" in b["issues"] and not b["trial"]


@pytest.mark.parametrize("override", [dict(peak_travel_mm=1.83), dict(projection_mm=(5, 4)),
                                      dict(guaranteed_off_mm=2), dict(plate_face_mm=math.inf),
                                      dict(setting_step_mm=0), dict(states=[])])
def test_bad_physical_inputs(override):
    with pytest.raises(ValidationError):
        request(**override)


def test_step_hole_centres_not_just_mass(tmp_path):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.changeset import _sha256
    from cadmcp.switch_plate import _reference

    for displacement in (0, .25):
        q = request()
        layout = plan_switch_plate(q)["layout"]
        layout["switch_x_mm"][0] += displacement
        writer = STEPControl_Writer()
        writer.Transfer(_reference(q, layout), STEPControl_AsIs)
        path = tmp_path/"sensor.step"
        writer.Write(str(path))
        ref = dict(native="plate.SLDPRT", native_sha256="a"*64, configuration="Default",
                   step=str(path), sha256=_sha256(path))
        result = plan_switch_plate(request(readback=ref), path.read_bytes())
        comp = result["readback"]
        assert comp["source_mm3"] == pytest.approx(comp["rebuilt_mm3"])
        assert comp["matched"] == (not displacement)
        assert bool(result["trial"]) == (not displacement)
        if displacement:
            assert result["issues"] == ["plate_geometry"]

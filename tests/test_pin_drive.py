"""Independent checks for the direct-backed two-jaw pin drive screen."""
import json
from types import SimpleNamespace

import pytest

from cadmcp.finger_search import bending, pin_loading
from cadmcp.pin_drive import PinDriveStudy, check_drive, requirements, screen
from test_finger_search import jaw, load, request, scene, transport


def drive(**edits):
    return dict(basis="test fixture only", closed_limit_mm=22.4, open_limit_mm=25.6,
                stroke_mm=3.6, stroke_unit="symmetric_pair", open_control="positioned",
                open_error_per_jaw_mm=.03, finger_limit_kg=.06, datum_behind_pad_mm=11,
                face_width_mm=8, pitch_mm=12, shank_max_mm=3, radial_error_mm=.08, interface_basis="trial",
                head_diameter_max_mm=5.5, head_projection_mm=3,
                force=dict(basis="hypothetical", unit="per_finger", low_N=5.23, high_N=5.57, min_bar=3.5,
                           max_bar=6.5, projection_limit_mm=132, evidence="bounded")) | edits


def study(**models):
    return PinDriveStudy(basis="test", min_bar=4.2, max_bar=5.8, alignment_error_mm=.0015, seated_tilt_deg=.008,
                         release_min_mm=.4, finger_extra_kg=.003, currency="CNY", candidates=models)


def setup(t=.002, motion=.001, upper=5.6):
    search = request(transport=transport(mount_motion_mm=motion), size_tolerance_mm=t, station_tolerance_mm=.12,
                     normal_per_jaw_n=(5.2, upper), stocks=[dict(root_mm=7)], transitions_mm=[96])
    tool = jaw(jaw_thickness_mm=4, open_per_side_mm=.55)
    fits = SimpleNamespace(pin_mm=(9.944, 9.969), bore_mm=(10.019, 10.044), gap_mm=(15.026, 15.061), ear_mm=(10.97, 10.99))
    return SimpleNamespace(tools=[tool], grip_case=load(), finger_search=search, fits=fits, pin_drive=study(A=drive()))


def evaluate(spec):
    s, tool, case = spec.finger_search, spec.tools[0], spec.grip_case
    loading = pin_loading(s, tool, 3500.0, 0, (-22.5, 22.5), 10)
    row = dict(root_mm=7, transition_mm=96, loads=bending(s, tool, case, 7, 96, loading))
    return requirements(s, tool, case, spec.fits, 10, row, loading, spec.pin_drive)


def test_soft_and_stiff_against_midpoint_integration_and_gravity_offset():
    spec = setup(.05, .015, 5.9)
    v = evaluate(spec)
    for sign, length, goal in zip([1, -1], [120, 121.5], v["compliance_mm_n"]):
        total = 0.
        for i in range(round(length*100)):
            x = (i+.5)/100
            depth = (4 if x < 96-sign*.12 else 7)+sign*.05
            total += .01*x*x/(206000*(7.5+sign*.05)*depth**3/12)
        assert total == pytest.approx(goal, abs=1e-8)
    stiff, soft = v["compliance_mm_n"]
    w = 3500.0*7850e-9*1.02*9.81
    # Compare the two contact positions at opposing thickness limits.
    upper = 7.05-stiff*(5.9-w/2)
    lower = 6.95-soft*(5.9+w/2)
    assert v["center_error_mm"] == pytest.approx((upper-lower)/2+.0015+v["free_error_mm"])
    assert v["radial_clearance_mm"] == pytest.approx(.025)
    assert v["center_reserve_mm"] < 0
    assert v["fixed_stop_min_mm"] > v["fixed_stop_max_mm"] and not v["fixed_stop_possible"]


@pytest.mark.parametrize("fields,reason", [
    (dict(head_projection_mm=4.75), "opposing_heads"), (dict(head_diameter_max_mm=7.5), "head_footprint"),
    (dict(pitch_mm=9), "bolt_pattern"), (dict(shank_max_mm=3.25), "bolt_pattern"),
    (dict(face_width_mm=7.5), "support_width"), (dict(open_limit_mm=25.1), "slider_opening"),
    (dict(stroke_mm=1.5), "loaded_stroke"), (dict(closed_limit_mm=23.6), "slider_closure"),
    (dict(open_control="end_stop", open_limit_mm=26.3, stroke_mm=5), "outside_open_sweep"),
    (dict(open_control="end_stop", open_limit_mm=24.70), "release_gap"),
    (dict(finger_limit_kg=.044), "finger_mass"), (dict(finger_limit_kg=None), "finger_mass"),
    (dict(force=None), "force_envelope"), (dict(interface_basis=None), "mount_evidence"),
    (dict(datum_behind_pad_mm=13), "projection_coverage"),
    (dict(force=drive()["force"] | dict(max_bar=5.5)), "pressure_coverage"),
    (dict(force=drive()["force"] | dict(evidence="nominal")), "force_bounds"),
    (dict(force=drive()["force"] | dict(unit="pair_sum")), "force_split"),
    (dict(force=drive()["force"] | dict(high_N=5.7)), "outside_preload_case")])
def test_unsuitable_or_unsubstantiated_drive(fields, reason):
    spec = setup()
    v = check_drive(study(B=drive(**fields)).candidates["B"], spec.pin_drive, spec.finger_search,
                    spec.tools[0], evaluate(spec), spec.fits)
    assert reason in v["issues"]+v["missing"]


def test_fixed_open_stop_just_above_minimum_release():
    spec = setup()
    candidate = study(A=drive(open_control="end_stop", open_limit_mm=24.87)).candidates["A"]
    result = check_drive(candidate, spec.pin_drive, spec.finger_search, spec.tools[0], evaluate(spec), spec.fits)
    assert result["pin_envelope_mm"] == pytest.approx(10.044/2)
    assert .4 < result["release_per_jaw_mm"] < .405 and not result["issues"]


def test_angular_limit_at_outer_ear_matches_oblique_cylinder():
    import math

    spec = setup()
    v = evaluate(spec)
    assert .01 < v["tilt_below_deg"] < .02
    angle = math.radians(v["tilt_below_deg"])
    # Transform the worst bore-edge point to the tilted pin frame.
    distance = (5.0095-v["center_error_mm"])*math.cos(angle)-18.5205*math.sin(angle)
    assert distance == pytest.approx(9.969/2, abs=1e-12)
    spec.pin_drive = spec.pin_drive.model_copy(update=dict(seated_tilt_deg=.02))
    v = evaluate(spec)
    assert v["tilted_reserve_mm"] < 0 < v["center_reserve_mm"]
    result = check_drive(spec.pin_drive.candidates["A"], spec.pin_drive, spec.finger_search, spec.tools[0],
                         v, spec.fits)
    assert result["issues"] == ["tilted_pin_binding"]


def test_order_and_pair_units():
    spec = setup()
    force = drive()["force"] | dict(unit="pair_sum", low_N=10.46, high_N=11.14, weaker_share_min=.5)
    a = drive(risk=1, total_cost_minor=140, manufacturing=4, installation=3, force=force,
              stroke_mm=1.8, stroke_unit="per_jaw")
    spec.pin_drive = study(first=a, cheaper=dict(a, risk=2, total_cost_minor=15),
                           failed=dict(a, risk=0, pitch_mm=9), difficult=dict(a, manufacturing=5))
    grid, tool = spec.finger_search, spec.tools[0]
    loading = pin_loading(grid, tool, 3600, 0, (-22.5, 22.5), 10)
    row = dict(root_mm=7, transition_mm=96, loads=bending(grid, tool, load(), 7, 96, loading))
    report = dict(rows=[row], loading=loading, eligible=[0])
    screen(report, spec, tool, 10)
    detail = report["drive"]["rows"]["0"]
    assert detail["ranking"]["preferred"] == ["first"] and "failed" not in detail["candidates"]
    v = detail["checks"]["first"]
    assert v["stroke_per_jaw_mm"] == 1.8 and v["force_per_jaw_n"] == [5.23, 5.57]
    assert .84 < v["required_travel_mm"] < .87
    assert not report["drive"]["purchase_authorized"]
    json.dumps(report, allow_nan=False)


def test_failed_registration_prevents_sw_queue_and_revised_pair_is_still_held(scene):
    from cadmcp.gateway.finger_trial import queue_for
    from cadmcp.learn.finger_search import select

    files = {}
    original = select(setup(.05, .015, 5.9), *scene, files.__setitem__)
    assert original["drive"]["finger_indices"] and original["issues"] == ["no_screened_pin_drive"]
    assert not files and not original["eligible"] and queue_for(dict(finger=original), "a"*64) is None
    revised = select(setup(), *scene, files.__setitem__)
    assert revised["eligible"] == [0] and revised["handoff"]["readback"]
    assert not revised["installation_verified"]
    assert revised["drive"]["rows"]["0"]["ranking"]["status"] == "incomplete_comparison"

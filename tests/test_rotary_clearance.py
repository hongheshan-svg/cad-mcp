"""Analytic contact windows, spatial gaps and repair trials, independent of CAD."""
import math

import pytest

from cadmcp.gateway.server import cad_plan_rotary_clearance
from cadmcp.rotary_clearance import RotarySweep, plan_rotary_clearance

BAR = [0, 3, -4, 0, 0, 1]
NEEDLE = [0, 2000, -.05, .05, 0, 1]
TARGET = [599.97, 600.03, 799.97, 800.03, 0, 1]


def request(m=NEEDLE, f=TARGET, **options):
    args = dict(basis="synthetic", axis="Z", origin_mm=[0, 0, 0], start_deg=0, end_deg=90,
                moving={"Link": m}, stationary={"Stop": f}, clearance_mm=.2)
    return {**args, **options}


def pair(*args, **kw):
    return plan_rotary_clearance(request(*args, **kw))["pairs"][0]


@pytest.mark.parametrize("axis", ["X", "Y", "Z"])
@pytest.mark.parametrize("reverse", [False, True])
def test_narrow_window_between_samples_in_translated_frame(axis, reverse):
    offset = [13, -17, 5]
    i = "XYZ".index(axis)

    def global_box(box):
        coords = box[2*(2-i):] + box[:2*(2-i)]
        return [v+offset[j//2] for j, v in enumerate(coords)]

    a, b = (90, 0) if reverse else (0, 90)
    row = pair(global_box(NEEDLE), global_box(TARGET), axis=axis, origin_mm=offset, start_deg=a, end_deg=b)
    assert row["overlap"] and not row["passed"]
    assert row["start_gap_mm"] > 500 and row["end_gap_mm"] > 500
    x, = row["contact_deg"]
    expected = [53.12483111081607, 53.13537353424135]
    assert x == pytest.approx(expected[::-1] if reverse else expected, abs=1e-9)


@pytest.mark.parametrize("threshold", [1e-6, .0001, .2, 2.])
@pytest.mark.parametrize("obstacle,angle", [
    ([5, 6, -1, 1, 0, 1], math.degrees(math.atan2(4, 3))),
    ([0, 2, 3, 4, 0, 1], 90.)])
def test_zero_duration_contact_is_independent_of_requested_gap(threshold, obstacle, angle):
    r = pair(BAR, obstacle, clearance_mm=threshold)
    span, = r["contact_deg"]
    assert span == pytest.approx([angle, angle], abs=1e-9)
    assert not r["overlap"] and not r["passed"]


def test_spatial_contact_and_containment():
    assert pair(BAR, [24, 25, 7, 8, 16, 17])["min_gap_mm"] == pytest.approx(25)
    touch = pair(NEEDLE, [*TARGET[:4], 1, 2])
    assert not touch["overlap"] and touch["contact_deg"]
    inside = pair(BAR, [-6, 6, -6, 6, -6, 6], start_deg=180, end_deg=-180)
    assert inside["overlap"] and inside["contact_deg"] == [[180, -180]]


def test_distance_is_euclidean_at_corner_and_roundoff_does_not_pass_at_limit():
    r = pair(BAR, [24, 25, 7, 8, 0, 1], clearance_mm=20.001)
    assert r["min_gap_mm"] == pytest.approx(20)
    assert r["check_deg"] == pytest.approx(69.39030706246794)
    assert r["clearance_review_deg"][0] == pytest.approx([68.3653425214553, 70.41527160348058])
    assert not r["contact_deg"] and not r["passed"]
    assert not pair(BAR, [24, 25, 7, 8, 0, 1], clearance_mm=20)["passed"]


def test_large_coordinates_narrow_clearance_root():
    row = pair([1, 300000, 1, 400000, 0, 1], [300000.1, 300002, 400000.1, 400002, 0, 1],
               start_deg=-1, end_deg=1)
    assert row["clearance_review_deg"][0][1] == pytest.approx(1.4075115475563407e-5, abs=1e-12)


def mirrored(**overrides):
    mate = dict(name="Right", basis="mirror test", normal="X", origin_mm=[1129.5, 0, 0],
                box_mm=[566.5, 1123.5, -27, -9, 0, 1130])
    return request([6, 563, -27, -9, 0, 1130], stationary={}, clearance_mm=2.5,
                   mirrored_mate={**mate, **overrides})


def test_opposing_pair_differs_from_static_obstacle():
    req = mirrored()
    r = cad_plan_rotary_clearance(RotarySweep(**req))
    assert r["ok"] and not r["passed"] and not r["production_release"]
    assert r["pairs"][0]["min_gap_mm"] == pytest.approx(1129.5-2*math.hypot(563, 27))
    assert r["pairs"][0]["check_deg"] == pytest.approx(math.degrees(math.atan2(27, 563)))
    req["stationary"] = {"Right": req.pop("mirrored_mate")["box_mm"]}
    static = plan_rotary_clearance(req)
    assert static["passed"] and static["request_sha256"] != r["request_sha256"]
    assert static["pairs"][0]["min_gap_mm"] == pytest.approx(math.hypot(566.5, 9)-math.hypot(563, 27))


def test_mirror_overlap_and_passage_past_plane():
    req = mirrored(origin_mm=[1127.1, 0, 0], box_mm=[564.1, 1121.1, -27, -9, 0, 1130])
    row = plan_rotary_clearance(req)["pairs"][0]
    assert row["overlap"] and row["min_gap_mm"] == 0
    start, end = row["contact_deg"][0]
    assert 0 < start < end < 6


@pytest.mark.parametrize("bad", [dict(normal="Z"), dict(origin_mm=[1129.5, 1, 0]),
                                  dict(name="Link"), dict(box_mm=[568, 1123.5, -27, -9, 0, 1130])])
def test_mirror_requires_verified_reflection(bad):
    with pytest.raises(ValueError):
        plan_rotary_clearance(mirrored(**bad))


@pytest.mark.parametrize("delta", [dict(end_deg=0), dict(start_deg=-360), dict(axis="t"),
                                    dict(clearance_mm=True), dict(stationary={}), dict(stationary={"Link": BAR}),
                                    dict(moving={"a": [0, 0, 1, 2, 3, 4]}), dict(clearance_mm=math.inf)])
def test_invalid_sweeps(delta):
    with pytest.raises(ValueError):
        plan_rotary_clearance(request(**delta))


def test_grid_relocation_changes_native_tasks_and_keeps_colliding_baseline():
    from rotary_fixture import fixture_jobs, probe_pose

    job = fixture_jobs()
    trial = job["sweep"]["relocation"]["trial"]
    assert not job["sweep"]["passed"] and trial["shift_mm"] == 56
    assert trial["checks"]["Link"]["minimum_witnesses_deg"] == pytest.approx([20.1130838733, 33.4219339653])
    assert job["plan"]["jobs"][0]["part"]["features"][0]["positions"][1] == [68, 14]
    assert job["plan"]["assembly"]["components"][1]["place"]["offset"] == [68, 14, 14]
    for j in job["plan"]["jobs"]:
        assert j["drawing"]["title_block"]["designer"] == "AI"
    pose = probe_pose(job, name="Test", angle_deg=90, original=True)
    assert pose.components[1].place.offset == pytest.approx((-58, -4, 16))
    assert fixture_jobs(3)["sweep"]["relocation"]["trial"]["shift_mm"] == 54


def test_no_candidate_if_other_fixed_or_moving_items_conflict():
    from rotary_fixture import fixture_request

    req = fixture_request().model_dump()
    req["stationary"]["Other"] = [70, 90, 3, 19, 14, 38]
    assert plan_rotary_clearance(req)["relocation"]["trial"] is None
    req["stationary"]["Other"] = [*req["stationary"]["Post"]]
    assert plan_rotary_clearance(req)["relocation"]["unaffected_conflicts"]

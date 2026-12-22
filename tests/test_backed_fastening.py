import base64
from copy import deepcopy
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.socket_head import socket_head
from test_adjuster_relief import invoke
from test_backed_joint import _block, _parts, AXES


def _pin(tmp, name, solid):
    data = _roundtrip({name: solid})[1]
    path = tmp/(name+".step")
    path.write_bytes(data)
    return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())


def _screw(tmp, length):
    code = f"Sample{length}"
    body = socket_head(6., length, 10., 3.5, head_chamfer=.2, tip_chamfer=.3, key_width=3.,
                       key_depth=1.9, key_point=.8, bottom="relieved")
    return dict(source=_pin(tmp, code, body), basis="test",
                external=dict(part_no=code, diameter_mm=6., pitch_mm=1., starts=1, hand="right",
                              basis="test", full_form_mm=[.5, length-1]),
                length_mm=length, length_error_mm=.15)


@pytest.fixture
def request_data(svc, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    parts = {k: dict(part=_pin(tmp_path, k, s), pose=identity()) for k, s in
             zip(("clamped", "tapped", "backing"), _parts(), strict=True)}
    return dict(**parts, axes_mm=AXES, neighbors={}, basis="fixture", currency="CNY",
                internal=dict(part_no="Tap", basis="test", diameter_mm=6., pitch_mm=1., starts=1,
                              hand="right", full_form_mm=[.5, 7.5]),
                required_overlap_mm=4., pilot_mm=5., grip_error_mm=.1, thickness_loss_mm=.1,
                face_error_mm=.05, face_reserve_mm=.1, radial_loss_mm=.05, bearing_min_mm=1.,
                stop_reserve_mm=.5, options=[_screw(tmp_path, 14)], export_code="Sample14", unresolved=[],
                tools=dict(basis="gauges", socket_flats_min_mm=2.99, straight_start_mm=.2, straight_end_mm=1.8,
                           insertion_mm=1.5, depth_error_mm=.05, engagement_min_mm=1., bottom_gap_mm=.1,
                           centering_mm=.01, phase_error_deg=.1, passage_gap_mm=.1, follow_mm=30., withdrawal_mm=6.,
                           drivers=[dict(code="A", flats_max_mm=2.9, straight_mm=25., cost=0, tail=[]),
                                    dict(code="B", flats_max_mm=3., straight_mm=25., cost=0, tail=[])]))


def _run(q):
    return invoke("cad_screen_backed_joint", request=q)


def test_registered_joint_trial_reopens_all_solids_and_checks_tip_and_key(request_data, tmp_path, svc):
    q = request_data
    q["options"].extend(_screw(tmp_path, L) for L in (12, 17))
    report = _run(q)
    assert report["ok"] and report["status"] == "hold" and not svc.sessions
    assert not any(report[k] for k in ("production_release", "purchase_authorized", "thread_verified",
                                       "assembly_authorized", "native_verified"))
    good, short, long = report["candidates"]
    assert not good["issues"] and not good["pending"] and good["common_drivers"] == ["A"]
    assert "insufficient_overlap" in short["issues"]
    assert {"backing_collision", "past_stop"} <= set(long["issues"])
    assert long["sites"][0]["nominal_overlap_mm3"]["backing"] > 0
    assert len(good["sites"]) == 2
    for site in good["sites"]:
        assert site["insertion_mm"] == [5.75, 6.25] and site["worst_gap_mm"] == 1.65
        assert site["thread"]["minimum_axial_overlap_mm"] == 4.75
        assert "socket_flats" in site["drivers"][1]["installed"]["failures"]
        assert site["nominal_overlap_mm3"]["tapped"] > 0 and site["nominal_overlap_mm3"]["backing"] == 0
    export = report["export"]
    assert export["same_solids"] and len(export["members"]) == 5
    assert hashlib.sha256(base64.b64decode(export["step_base64"])).hexdigest() == export["sha256"]
    section = export["section"]
    assert section["axis_mm"] == list(AXES[0]) and section["z_range_mm"] == [-20, 7]
    assert section["members"]["backing"]["area_mm2"] == pytest.approx(11*1.7*7)
    assert not report["selection_review"]["preferred"]


def test_sweep_detects_guard_only_during_removal(request_data, tmp_path):
    q = request_data
    q["neighbors"]["stop"] = dict(part=_pin(tmp_path, "stop", _block(-60, 1)), pose=identity())
    r = _run(q)
    screw, = r["candidates"]
    assert not r["export"] and screw["issues"] == ["no_common_driver"]
    site = screw["sites"][0]
    assert not site["installed_hits"]
    hit = site["drivers"][0]["sweep"]["hits"][0]
    assert hit["neighbor"] == "neighbor:stop" and hit["status"] == "blocked"


@pytest.mark.parametrize("bad", ["short", "no_form", "part", "seat", "tip", "reversed", "driver", "reject"])
def test_no_export_with_unverified_or_failed_fit(request_data, bad):
    q = request_data
    screw = q["options"][0]
    if bad == "short":
        q["required_overlap_mm"] = 4.751
    if bad == "no_form":
        q["internal"].pop("full_form_mm")
    if bad == "part":
        screw["length_mm"] = 14.2
    if bad == "seat":
        q["clamped"]["pose"][1][3] = .05
    if bad == "tip":
        screw["external"]["full_form_mm"][0] = .2
    if bad == "reversed":
        screw["external"]["hand"] = "left"
    if bad == "driver":
        q["tools"]["socket_flats_min_mm"] = 3.1
    if bad == "reject":
        screw["safety"] = "fail"
    r = _run(q)
    if bad in ("part", "seat", "tip"):
        assert "error" in r
    else:
        assert r["ok"] and not r["export"] and not r["selection_review"]["preferred"]
        if bad == "no_form":
            assert r["candidates"][0]["pending"] == ["internal_full_form"]


def test_overlap_can_pass_while_shoulder_enters_pilot(request_data):
    request_data["options"][0]["external"]["full_form_mm"] = [.5, 6.]
    result = _run(request_data)
    row, = result["candidates"]
    assert row["sites"][0]["thread"]["minimum_axial_overlap_mm"] == 4.75
    assert row["pending"] == ["external_runout_inside_pilot"] and not result["export"]


def test_selection_requires_evidence_and_risk_beats_price(request_data):
    q = request_data
    first = q["options"][0]
    first.update(safety="pass", residual_risk=1, total_cost_minor=100, manufacturing_difficulty=1,
                 installation_difficulty=2)
    second = deepcopy(first)
    second["external"]["part_no"] = "Other"
    second.update(residual_risk=2, total_cost_minor=1)
    q["options"].append(second)
    q["export_code"] = None
    assert not _run(q)["selection_review"]["preferred"]
    q["evidence"] = "registered"
    assert _run(q)["selection_review"]["preferred"] == ["Sample14"]
    q["unresolved"] = ["inconsistent drawing depth"]
    assert not _run(q)["selection_review"]["preferred"]


def test_backed_joint_activity(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["backed-joint"])
    assert "cad_screen_backed_joint" in plan["activities"]["suggested_tools"]
    assert "cad_screen_backed_joint" in str(invoke("cad_get_workflow", topics=plan["topics"]))

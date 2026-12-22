import base64
import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.backed_patterns import BackedPatterns
from cadmcp.gateway import server
from cadmcp.learn.step_pair import _read
from cadmcp.learn.step_change import _difference
from test_adjuster_relief import invoke
from test_backed_loads import group, request_data  # noqa: F401


def example(group):
    group["states"][0]["forces"] = [dict(force_N=[0, 55, 0], at_mm=[0, 0, -48])]
    return dict(template=group, interface="new_pair", basis="fixture", web_min_mm=.4, y_pitches_mm=[22, 18, 14],
                foot=dict(part_no="F01", title="Test", project="Sample", material="45#",
                          corner_radius_mm=0, surface_treatment="待核", sheet="A3"))


def run(q):
    return invoke("cad_trial_backed_patterns", request=q)


def test_new_pair_improves_service_margin_but_cannot_modify_equipment(group, svc):
    q = example(group)
    r = run(q)
    assert r["ok"] and not svc.sessions
    assert not r["production_release"] and not r["modify_existing_authorized"]
    assert not r["selection_review"]["preferred"] and not r["assembly_authorized"]
    assert r["trial_index"] == 1 and not r["comparison_complete"]
    old, new, bad = r["patterns"]
    assert old["screening"] == "conflict" and old["window"]["reserve_N"] < 0
    assert new["screening"] == "trial_only" and new["window"]["reserve_N"] > 0
    assert new["axes_mm"] == [[12, 9], [-12, -9], [12, -9], [-12, 9]]
    assert new["proof"]["clamped"]["inverse_same_solid"] and new["proof"]["tapped"]["inverse_same_solid"]
    assert bad["screening"] == "not_verified" and "web" in bad["reason"]
    assert r["review"]["distribution"]["cases"][0]["moment_Nmm"] == [2200, 0, 0]
    assert len(r["jobs"]) == 1 and r["jobs"][0]["drawing"]["title_block"]["designer"] == "AI"
    assert r["trial"]["passed"] and r["trial"]["source_checked"]
    assert r["trial_to_assembly"][2] == [0, 0, -1, -8]
    assert r["export"]["assembly"]["same_solids"]
    for key, data in r["export"]["plates"].items():
        raw = base64.b64decode(data["step_base64"])
        assert hashlib.sha256(raw).hexdigest() == data["sha256"]
        original = group["joint"][key]["part"]
        with open(original["file"], "rb") as fh:
            source = fh.read()
        assert hashlib.sha256(source).hexdigest() == original["sha256"]
        assert not _difference(_read(raw), _read(source))["same_solid"]


def test_fixed_mode_retains_hole_pitch_and_can_decline_all(group):
    q = example(group)
    del q["interface"], q["y_pitches_mm"]
    r = run(q)
    assert not r["jobs"] and not r["export"] and r["trial_index"] is None
    assert len(r["patterns"]) == 1 and r["patterns"][0]["baseline"]
    group["states"][0]["forces"][0]["force_N"] = [0, 10, 0]
    r = run(q)
    assert r["trial_index"] == 0 and len(r["jobs"]) == 1
    assert r["patterns"][0]["proof"]["clamped"]["added_mm3"] == 0
    q["foot"]["corner_radius_mm"] = 1.
    assert "error" in run(q)


def test_no_output_for_invalid_frame_or_unchecked_process(group):
    q = example(group)
    for change in (dict(interface="fixed"), dict(x_pitches_mm=list(range(1, 9))),
                   dict(foot=dict(q["foot"], part_no="Tap")),
                   dict(template=dict(group, process=None))):
        with pytest.raises(ValidationError):
            BackedPatterns.model_validate(dict(q, **change))
    group["joint"]["axes_mm"][0] = (12.1, 7)
    with pytest.raises(ValidationError):
        BackedPatterns.model_validate(q)


def test_lateral_change_at_offset_point_blocks_single_direction_winner(group):
    q = example(group)
    q["y_pitches_mm"] = [18]
    group["states"][0]["forces"][0]["at_mm"][1] = 30
    group["states"].append(dict(case="across", design_factor=1, gravity_m_s2=[0, 0, 0],
                                forces=[dict(at_mm=[0, 30, -48], force_N=[55, 0, 0])]))
    r = run(q)
    assert r["comparison_complete"] and r["trial_index"] is None and not r["export"] and not r["jobs"]
    along, across = r["patterns"][1]["cases"]
    assert not along["failures"]
    assert any("slip" in s["reasons"] for s in across["failures"])


def test_fixed_interface_activity(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["backed-patterns"])
    assert "cad_trial_backed_patterns" in plan["activities"]["suggested_tools"]
    assert "cad_trial_backed_patterns" in str(invoke("cad_get_workflow", topics=plan["topics"]))

"""Do not mistake a drive opening for fastener extraction or supersede original documents."""
import base64
import hashlib
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.access_revision import AccessRevision, rotation_bound
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.access_revision import design_access_revision
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _write_step
from test_pivot_installation import models
from test_pivot_joint import request


def example(models, **updates):
    def ref(k):
        return dict(file=k, sha256=hashlib.sha256(models[k]).hexdigest())

    install = dict(basis="fixture", plate=dict(part=ref("plate"), pose=translate(0, 0, 0)),
                   neighbors={}, sides=["+Y"], clearance_mm=1., head_min_mm=7.7, min_support_mm2=1500,
                   drivers=dict(one=dict(tip_mm=9, extension_mm=18, barrel_mm=50, barrel_length_mm=60)),
                   base_tools=dict(S1=dict(center_mm=[32, -5], diameter_mm=8, access="in_place")),
                   include_step=True)
    joint = request(source=ref("base"), installation=install)
    return AccessRevision.model_validate(dict(
        joint=joint, basis="counterbore test", service="drive", driver_mm=4.5, head_mm=8,
        reach_mm=40, barrel_mm=23, diameter_pm_mm=.1, axis_error_mm=.1, min_web_mm=2.,
        diameters_mm=[6.5, 7., 10.5], protections=[dict(pilot_mm=6.8, outside_mm=8, count=1)],
        covers={}, part_no="C-001", title="Plate", material="test", revision="A") | updates)


def run(models, **updates):
    q = example(models, **updates)
    original = q.model_dump()
    result = design_access_revision(q, lambda item: models[item.file])
    assert q.model_dump() == original
    json.dumps(result, allow_nan=False)
    return result


def test_drive_replay_keeps_shoulder_and_original(models):
    result = run(models)
    assert not result["issues"]
    assert not result["before"]["geometric_routes"] and result["after"]["geometric_routes"]
    assert result["after"]["base_tools"]["S1"]["clear_after"]
    assert result["change"]["diameter_mm"] == 7
    assert not result["head_removal_verified"] and not result["rework_authorized"]
    assert result["diameters"][1]["head_gap_lower_mm"] < 0
    assert result["change"]["bores"]["before_only"]["count"] == 0
    assert result["change"]["difference"]["removed"]["volume_mm3"] == pytest.approx(math.pi*3.5**2*20)
    assert result["installed"]["readback"]
    assert result["comparison"]["original_envelope_exceeds_new_hole"] == ["S1"]
    assert hashlib.sha256(base64.b64decode(result["plate"]["step_base64"])).hexdigest() == result["plate"]["sha256"]


def test_head_requirement_not_replaced_with_smaller_tool(models):
    result = run(models, service="head_passage")
    assert result["issues"] == ["no_safe_geometric_window"] and "plate" not in result
    assert result["diameters"][1]["issues"] == ["access_clearance"]
    assert result["diameters"][2]["issues"] == ["incomplete_stock:S1"]


def test_insufficient_reach_and_cover(models):
    assert run(models, reach_mm=20)["issues"] == ["short_reach:S1"]
    parts = dict(models, shield=_write_step(_box(40, 48, -9, 0, 51, 60)))
    item = dict(part=dict(file="shield", sha256=hashlib.sha256(parts["shield"]).hexdigest()),
                pose=translate(0, 0, 0))
    result = run(parts, covers={"shield": item})
    assert result["issues"] == ["cover:S1/shield"]
    assert result["sites"]["S1"]["covers"]["shield"]["barrel_mm"] == 0


def test_rotation_envelope_uses_continuous_bound():
    disks = [(math.cos(i*math.pi/8)*20, math.sin(i*math.pi/8)*20, 2.) for i in range(16)]
    report = rotation_bound(20, disks, 2)
    assert report["excluded_at_all_angles"] and not report["travel_verified"]
    assert report["clearance_radius_upper_mm"] >= 40*math.sin(math.pi/32)-2
    assert not rotation_bound(20, disks, 1)["excluded_at_all_angles"]


def test_cli_blocks_without_invoking_sw_and_keeps_step_inputs(tmp_path, monkeypatch, models):
    from cadmcp.gateway import server, turned_review

    monkeypatch.setattr(server, "_svc", None)
    monkeypatch.setattr(turned_review, "require", lambda: None)
    q = example(models)
    for item in (q.joint.source, q.joint.installation.plate.part):
        path = tmp_path/(item.file+".step")
        path.write_bytes(models[item.file])
        item.file = str(path)
    request_file = tmp_path/"review.json"
    request_file.write_text(q.model_dump_json(), "utf8")
    report = turned_review.run_review(request_file, tmp_path, "access", False)
    assert report["ok"] and not report["executed"] and report["files"][0].endswith(".SLDPRT")
    q.service = "head_passage"
    request_file.write_text(q.model_dump_json(), "utf8")
    held = turned_review.run_review(request_file, tmp_path, "access", True)
    assert not held["ok"] and held["stage"] == "design_withheld"
    assert not held["executed"] and not held["production_release"]
    assert (tmp_path/"plate.step").read_bytes() == models["plate"]


def test_revision_requires_specific_activity():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    library = Library.default()
    selected = plan_workflow([], library, activities=["pivot-access"])
    assert "slot-adjustment#原位检修与配板改型" in selected["topics"]
    assert "cad_revise_pivot_access" in selected["activities"]["suggested_tools"]
    plain = plan_workflow([], library, activities=["pivot-joint"])
    assert "cad_revise_pivot_access" not in plain["activities"]["suggested_tools"]


def test_access_validation_and_wrong_protection(models):
    with pytest.raises(ValueError, match="count mismatch"):
        run(models, protections=[dict(pilot_mm=6.8, outside_mm=8, count=2)])
    with pytest.raises(ValueError, match="duplicate diameter"):
        example(models, diameters_mm=[10, 10])
    with pytest.raises(ValueError, match="distinct plate"):
        example(models, part_no="T001")

import math

import pytest
from pydantic import ValidationError

from cadmcp.drawing_scope import spec_digest
from cadmcp.gateway import server
from cadmcp.gateway.drawing_pool import DrawingJob, _prepare
from cadmcp.ir.resolve import resolve_part
from cadmcp.support import SupportRequest, plan_support
from support_study import support_study
import retired_entries as retired


def test_no_template_compiles_three_parts_and_six_occurrences():
    request = support_study()
    frozen = request.model_dump()
    result = retired.cad_plan_support(request)
    assert request.model_dump() == frozen
    assert result["ok"] and result["status"] == "hold" and not result["production_release"]
    assert result["selected"] == "Compact"
    small, tight, loose, wide, picked = result["options"]
    assert small["rejected"] == ["spacer.support"]
    assert tight["rejected"] == ["spacer.clearance"]
    assert loose["rejected"] == ["spread", "diagonal"]
    assert not wide["rejected"] and not picked["rejected"]
    assert wide["spacer"]["total_cost"] < picked["spacer"]["total_cost"]
    assert picked["total_cost"] == pytest.approx(124 * 82 * .004 + 4 * 5.5)
    assert picked["total_cost"] < wide["total_cost"]
    assert picked["bottom_clearance_mm"] == .37 and picked["top_clearance_mm"] == .62
    assert picked["opening_radius_max_mm"] == 5.18
    assert picked["spacer"]["support_mm2"] == pytest.approx(math.pi * (10.65**2 - 5.28**2))
    assert picked["spacer"]["height_pm_mm"] == .15
    assert picked["spread_mm"] == .1 and picked["diagonal_mm"] == .2
    assert picked["passage_height_min_mm"] == 45.95 and picked["passage_width_min_mm"] == 65.7
    assert result["plan_sha256"] == spec_digest({k: result[k] for k in ("jobs", "assembly", "assembly_drawing")})
    review = result["assembly_review"]
    assert review["instances"] == 6 and review["size_mm"] == [124, 82, 70]
    assert {r["part_no"]: r["qty"] for r in review["bom"]} == {"TRS-01": 1, "TRS-02": 1, "TRS-03": 4}
    for raw in result["jobs"]:
        job = DrawingJob.model_validate(raw)
        assert _prepare(job, 25)["dimensions"]
        assert job.drawing.title_block["designer"] == "AI"
        assert any("禁止投产" in t for t in job.drawing.notes)
        p = resolve_part(job.part)
        if p.part_no == "TRS-03":
            assert p.shaft_steps == [(46, 22)] and p.shaft_bores[0]["d"] == 9
        else:
            assert job.part.parameters["Bore"] == (9 if p.part_no == "TRS-01" else 9.5)
            assert len(job.part.features[0].positions) == 4
    assert result["assembly_drawing"]["title_block"]["designer"] == "AI"


@pytest.mark.parametrize("path,value,reason", [
    ("bottom.hole_mm", 8.7, "bottom_clearance"),
    ("top.hole_mm", 8.7, "top_clearance"),
    ("bottom.hole_mm", 14, "spacer.support"),
    ("top.edge_loss_mm", 2, "spacer.support"),
    ("top.thickness_pm_mm", .11, "spacer.height"),
    ("max_spread_mm", .099, "spread"),
    ("max_diagonal_mm", .199, "diagonal"),
    ("passage_height_mm", 45.96, "passage_height"),
    ("max_width_mm", 124.19, "width"),
    ("max_depth_mm", 82.19, "depth"),
    ("fixed_pitch_mm", (86, 46), "passage_width"),
    ("fixed_pitch_mm", (88, 44), "pitch_y"),
    ("fixed_pitch_mm", (88, 22.1), "post_gap"),
    ("fixed_pitch_mm", (88, 23.99), "tool_access"),
    ("fixed_pitch_mm", (88, 12), "plate_web"),
    ("fixed_pitch_mm", (88, 7), "seat"),
])
def test_hard_constraints_never_emit_partial_jobs(path, value, reason):
    raw = support_study().model_dump()
    raw["options"] = raw["options"][-1:]
    parent, sep, field = path.partition(".")
    if sep:
        raw[parent][field] = value
    else:
        raw[path] = value
    result = plan_support(raw)
    assert reason in result["options"][0]["rejected"]
    assert not result["jobs"] and result["selected"] is None
    assert "assembly" not in result and "assembly_drawing" not in result


def test_change_propagates_and_forces_reselection():
    r = support_study()
    r.project, r.number_prefix = "Fixture2", "FX2"
    r.bottom.hole_mm = 14
    r.target_mm = 76
    r.passage_width_mm = 66
    r.fixed_pitch_mm = (94, 50)
    plan = plan_support(r)
    assert plan["selected"] == "Wide"
    assert plan["assembly"]["parameters"] == dict(PX=94, PY=50, BaseT=14, TopZ=66)
    assert plan["jobs"][0]["part"]["parameters"] == dict(H=52, B=9, D=26)
    assert plan["assembly"]["name"] == "Fixture2"
    assert plan["assembly_review"]["size_mm"] == [132, 88, 76]
    assert all(job["part"]["part_no"].startswith("FX2-") for job in plan["jobs"])


def test_stale_or_missing_evidence_does_not_pass():
    r = support_study()
    result = plan_support(r)
    args = [r, result["request_sha256"], result["plan_sha256"], {}, {}, {}, []]
    assert not retired.cad_check_support(*args)["passed"]
    args[2] = "changed"
    assert retired.cad_check_support(*args)["issues"] == ["support plan changed"]
    r.basis = "different basis"
    assert retired.cad_check_support(*args)["issues"] == ["support requirements changed"]
    r.max_depth_mm = 1
    assert retired.cad_check_support(*args)["issues"] == ["no feasible support"]


@pytest.mark.parametrize("key,value", [
    ("project", "../trial"), ("grid_mm", 0), ("min_edge_mm", math.inf),
    ("target_mm", 24), ("max_width_mm", True), ("fixed_pitch_mm", ["8", 40]),
    ("post_offset_mm", -1), ("basis", "  "), ("options", []),
])
def test_invalid_inputs(key, value):
    with pytest.raises(ValidationError):
        SupportRequest.model_validate({**support_study().model_dump(), key: value})


def test_invalid_plate_and_repeated_codes():
    req = support_study()
    req.bottom.hole_pm_mm = 10
    with pytest.raises(ValidationError):
        plan_support(req)
    req = support_study()
    req.options[-1].code = "WIDE"
    with pytest.raises(ValidationError):
        plan_support(req)

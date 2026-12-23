import math

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from cadmcp.gateway.drawing_pool import DrawingJob, _prepare
from cadmcp.ir.resolve import resolve_part
from cadmcp.spacer import SpacerRequest, plan_spacer
from inspection_stand import project
from spacer_study import spacer_study
import retired_entries as retired


def test_cost_never_rescues_insufficient_support_or_clearance():
    req = spacer_study()
    result = retired.cad_plan_spacer(req)
    assert result["ok"] and result["status"] == "hold" and not result["production_release"]
    assert result["selected"] == "Light"
    assert [r["rejected"] for r in result["options"]] == [["support"], ["clearance"], [], []]
    best = result["options"][2]
    assert best["height_pm_mm"] == 0.13
    assert best["clearance_mm"] == 0.35
    assert best["support_mm2"] == pytest.approx(math.pi * (10.65**2 - 5**2))
    assert best["total_cost"] == 12
    job = DrawingJob.model_validate(result["jobs"][0])
    assert job.drawing.scale == 5
    assert job.drawing.title_block["designer"] == "AI"
    assert job.drawing.title_block["Quantity"] == "2"
    assert any("禁止投产" in n for n in job.drawing.notes)
    assert _prepare(job, 25)["dimensions"]
    solid = resolve_part(job.part)
    assert solid.shaft_steps == [(46, 22)]
    assert solid.shaft_bores[0]["through"] and solid.shaft_bores[0]["d"] == 9
    brief, jobs, assembly = project(height=req.target_mm, pitch=84, thickness=req.stack_mm, revision=req.revision)
    jobs[1] = job
    plan = retired.cad_compile_project_brief(brief, jobs, assembly)
    assert plan["trace"][req.model]["job_sha256"] == result["job_sha256"]
    brief.inputs["height"].value_mm += 1
    changed = retired.cad_compile_project_brief(brief, jobs, assembly)
    assert changed["trace"][req.model]["job_sha256"] != result["job_sha256"]


def test_order_and_trace():
    req = spacer_study()
    light, wide = req.options[-2:]
    wide.unit_cost = light.unit_cost
    wide.manufacturing_rank = 0
    wide.installation_rank = 2
    assert plan_spacer(req)["selected"] == "Wide"
    wide.manufacturing_rank = 1
    before = plan_spacer(req)
    assert before["selected"] == "Light"
    req.basis = "updated source"
    assert plan_spacer(req)["request_sha256"] != before["request_sha256"]
    wide.installation_rank = 1
    req.options.reverse()
    assert plan_spacer(req)["selected"] == "Light"


@pytest.mark.parametrize("fields,option,reason", [
    ({"target_pm_mm": 0.129}, {}, "height"),
    ({"target_mm": 69}, {}, "length_limit"),
    ({"seat_outer_min_mm": 16}, {}, "support"),
    ({"seat_opening_max_mm": 16}, {}, "support"),
    ({"min_wall_mm": 6.41}, {}, "wall"),
    ({"envelope_diameter_mm": 22.29}, {}, "envelope"),
    ({"offset_max_mm": 0.21}, {}, "clearance"),
    ({}, {"bore_pm_mm": 9}, "positive_bore"),
    ({"target_mm": 15}, {"edge_loss_mm": 1}, "straight_length"),
    ({}, {"edge_loss_mm": 1, "outer_mm": 20, "bore_mm": 16}, "flat_end"),
])
def test_fail_closed(fields, option, reason):
    raw = spacer_study().model_dump()
    raw.update(fields)
    raw["options"] = [{**raw["options"][2], **option}]
    result = plan_spacer(raw)
    assert reason in result["options"][0]["rejected"]
    assert result["selected"] is None and not result["jobs"] and not result["production_release"]


def test_exact_limits_and_quantity_independent_of_stack():
    req = spacer_study()
    req.stack_pm_mm = 0.1
    req.envelope_diameter_mm = 22.3
    req.min_clearance_mm = 0.35
    req.quantity = 10
    assert plan_spacer(req)["selected"] == "Light"
    assert plan_spacer(req)["length_mm"] == 46


@pytest.mark.parametrize("key,value", [
    ("target_mm", 14), ("stack_mm", 0), ("quantity", True), ("offset_max_mm", -1),
    ("target_mm", math.nan), ("min_wall_mm", math.inf), ("seat_outer_min_mm", 9),
    ("basis", " "), ("shaft_max_mm", "8"), ("extra", 0), ("options", []),
])
def test_invalid_requirements(key, value):
    with pytest.raises(ValidationError):
        SpacerRequest.model_validate({**spacer_study().model_dump(), key: value})


@pytest.mark.parametrize("key,value", [
    ("code", "TIGHT"), ("unit_cost", None), ("unit_cost", -1), ("manufacturing_rank", True),
    ("installation_rank", 1.5), ("source", ""), ("length_pm_mm", -0.01),
])
def test_invalid_candidate(key, value):
    raw = spacer_study().model_dump()
    raw["options"][0][key] = value
    with pytest.raises(ValidationError):
        plan_spacer(raw)

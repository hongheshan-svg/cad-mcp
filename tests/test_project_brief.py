import pytest

from cadmcp.gateway import server
from cadmcp.gateway.drawing_pool import DrawingJob, _prepare
from cadmcp.ir.resolve import resolve_part
from cadmcp.process_order import ProcessRoute
from cadmcp.project_brief import ProjectBrief
from inspection_stand import brief, templates
import retired_entries as retired


def compile_case(req, jobs):
    return retired.cad_compile_project_brief(req, jobs)


@pytest.mark.parametrize("pitch,t", [(80, 10), (96, 12)])
def test_stack_and_pitch_reach_resolved_geometry_and_queue(pitch, t):
    jobs = templates()
    original = [x.model_dump() for x in jobs]
    req = brief(pitch=pitch, thickness=t)
    result = compile_case(req, jobs[::-1])
    assert result["ok"] and result["status"] == "hold" and not result["production_release"]
    assert [x.model_dump() for x in jobs] == original
    ready = [DrawingJob.model_validate(row) for row in result["jobs"]]
    for job in ready:
        assert _prepare(job, 25)["dimensions"]
    base, sleeve = [resolve_part(job.part) for job in ready]
    assert base.bbox.xmax - base.bbox.xmin == pitch + 40
    assert base.thickness == t
    assert base.thickness + sleeve.shaft_steps[0][0] == 50
    assert result["trace"]["StandSleeve"]["demand"]["checks"] == req.parts["StandSleeve"].checks
    assert result["trace"]["StandSleeve"]["changed_parameters"] == ["H"]


def test_local_changes_and_provenance():
    jobs = templates()
    a = compile_case(brief(), jobs)
    b = compile_case(brief(pitch=96), jobs)
    assert a["brief_sha256"] != b["brief_sha256"]
    assert a["trace"]["StandBase"]["basis_sha256"] != b["trace"]["StandBase"]["basis_sha256"]
    assert a["trace"]["StandSleeve"] == b["trace"]["StandSleeve"]
    changed = brief()
    changed.inputs["plate"].source = "rechecked against another reference"
    c = compile_case(changed, jobs)
    for name, record in a["trace"].items():
        assert record["basis_sha256"] != c["trace"][name]["basis_sha256"]
    assert a["jobs"] == c["jobs"]


@pytest.mark.parametrize("value", [True, "5", float("inf"), float("nan")])
def test_reject_nonfinite_or_coerced_length(value):
    with pytest.raises(ValueError):
        brief(height=value)


@pytest.mark.parametrize("defect", [
    "missing", "extra", "duplicate", "number", "wrong_number", "wrong_project", "wrong_model", "no_source",
    "unused", "unbound", "unknown", "disconnected", "expression", "empty", "zero", "overflow", "impossible",
])
def test_never_schedule_a_partial_project(defect):
    jobs, req = templates(), brief()
    base, tube = jobs
    demand = req.parts["StandSleeve"]
    if defect == "missing":
        jobs.pop()
    elif defect == "extra":
        del req.parts["StandBase"]
    elif defect == "duplicate":
        tube.drawing.name = base.part.name.lower()
    elif defect == "number":
        tube.part.part_no = base.part.part_no.lower()
    elif defect == "wrong_number":
        tube.part.part_no = "OTHER"
    elif defect == "wrong_project":
        base.drawing.title_block["Project"] = "Other"
    elif defect == "wrong_model":
        base.drawing.model = "Other"
    elif defect == "no_source":
        req.inputs["height"].source = " "
    elif defect == "unused":
        req.inputs["ignored"] = req.inputs["plate"]
    elif defect == "unbound":
        del req.inputs["plate"]
    elif defect == "unknown":
        demand.drivers_mm["Z"] = {"height": 1}
    elif defect == "disconnected":
        tube.part.base.steps[0].length = 42
    elif defect == "expression":
        tube.part.parameters["H"] = "32+2"
    elif defect == "empty":
        demand.drivers_mm["H"] = {}
    elif defect == "zero":
        demand.drivers_mm["H"]["plate"] = 0
    elif defect == "overflow":
        demand.drivers_mm["H"]["height"] = 1e308
    elif defect == "impossible":
        req.inputs["height"].value_mm = 1
    result = compile_case(req, jobs)
    assert not result["ok"] and result["error"]["code"] == "SPEC_INVALID" and "jobs" not in result


def test_nested_driving_formula_preserved():
    jobs = templates()
    jobs[1].part.parameters["Total"] = "H + 2"
    jobs[1].part.base.steps[0].length = "Total"
    result = compile_case(ProjectBrief.model_validate(brief().model_dump()), jobs)
    assert result["ok"]
    assert resolve_part(DrawingJob.model_validate(result["jobs"][1]).part).shaft_steps == [(42, 24)]


def test_route_gateway_rejects_reversal_and_missing_station():
    route = ProcessRoute(direction=[1, 0, 0], basis="sample", stations=["A", "B"])
    result = retired.cad_check_process_order(route, {"A": [0, 0, 0], "B": [-1, 0, 0]})
    assert result["ok"] and not result["passed"] and result["issues"][0]["code"] == "out_of_order"
    assert not retired.cad_check_process_order(route, {"B": [1, 0, 0]})["passed"]

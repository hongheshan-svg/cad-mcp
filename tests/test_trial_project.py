"""MCP trial routing, re-use, STEP identity and restart, without opening CAD."""
import asyncio
import hashlib
from copy import deepcopy

import pytest

from cadmcp.gateway import drawing_pool, server
from cadmcp.gateway.jobs import JobCancelled
from test_step_group_absolute import _registration
from test_step_rigid_groups import _groups, _stations


def call(tool, **args):
    return asyncio.run(server.mcp.call_tool(tool, args)).structured_content


@pytest.fixture
def uses(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    result = []
    for source, number, thickness in (("B", "P-1", 4), ("A", "P-1", 4), ("C", "P-2", 5)):
        part = dict(name="Plate", part_no=number, title="平板", material="45#",
                    base=dict(type="extrude", profile=dict(shape="rect", width=40, height=26), thickness=thickness))
        drawing = dict(model="Plate", title_block=dict(designer="Old", checker="Other", revision="T1"))
        result.append(dict(source=source, quantity=7, part=part, drawing=drawing))
    return result


def plan(uses):
    return call("cad_plan_trial_project", project="Test", uses=uses)


def test_trial_project_resume(svc, uses, monkeypatch):
    first = plan(uses)
    assert first["ok"], first
    assert first["preflight"]["status"] == "compiled"
    assert [d["save_target"] for d in first["preflight"]["documents"] if d["kind"] == "drawing"] == [
        "Trial_P-1_DRW.SLDDRW", "Trial_P-2_DRW.SLDDRW"]
    assert [r["quantity"] for r in first["register"]] == [14, 7]
    assert not first["production_release"] and not first["native_executed"] and not svc.sessions
    jobs = first["jobs"]
    assert len(jobs) == 2 and "views" not in jobs[0]["drawing"]
    assert jobs[0]["drawing"]["title_block"] == dict(Project="Test", designer="AI", revision="TRIAL")
    for job in jobs:
        assert job["part"]["name"] == job["drawing"]["model"]
        assert job["drawing"]["name"] == job["part"]["name"] + "_DRW"
    svc.change_begin("Test")
    monkeypatch.setattr(drawing_pool, "_available",
                        lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    with pytest.raises(JobCancelled) as paused:
        svc.drawing_pool.run(svc, [drawing_pool.DrawingJob(**j) for j in jobs],
                             cancelled=lambda: len(svc._models()) == 3)
    assert paused.value.details["remaining"] == 1
    saved = {k: v.file.stat().st_mtime_ns for k, v in svc._models().items()}
    retry = plan(uses[::-1])
    assert retry["jobs"] == jobs
    done = call("cad_draw_parallel", jobs=jobs, resume=True, background=False)
    assert done["resumed"] == 3 and done["review"]["drawings"] == 2
    assert all(svc._models()[k].file.stat().st_mtime_ns == v for k, v in saved.items())


@pytest.mark.parametrize("fault", ["revision", "model", "shape", "alias", "path", "source", "issue", "quantity", "case"])
def test_trial_conflicts_never_form_queue(uses, fault):
    item = uses[1]
    if fault == "revision":
        item["drawing"]["title_block"]["revision"] = "T2"
    if fault == "model":
        item["drawing"]["model"] = "Other"
    if fault == "shape":
        item["part"]["base"]["thickness"] = 8
    if fault == "alias":
        uses[2]["part"]["part_no"] = "P-1_DRW"
    if fault == "path":
        item["part"]["part_no"] = "../test"
    if fault == "source":
        item["source"] = "b"
    if fault == "issue":
        item["issues"] = ["neighbor"]
    if fault == "quantity":
        item["drawing"]["title_block"]["数量"] = "2"
    if fault == "case":
        item["part"]["part_no"] = "p-1"
    report = plan(uses)
    assert report["error"]["code"] == "SPEC_INVALID" and "jobs" not in report


def test_wrong_compiled_target_blocks_queue(uses, monkeypatch):
    from cadmcp.gateway import sw_preflight

    compile_sheet = sw_preflight.compile_model_drawing

    def wrong_save(*args, **kwargs):
        ops = compile_sheet(*args, **kwargs)
        next(op for op in ops if op.op == "save_as").args["name"] = "other"
        return ops

    monkeypatch.setattr(sw_preflight, "compile_model_drawing", wrong_save)
    result = plan(uses)
    assert result["error"]["code"] == "SPEC_INVALID" and "jobs" not in result


def test_step_registration_policy_and_whole_station_shift(tmp_path, svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    path = tmp_path/"station.step"
    path.write_bytes(_stations())
    args = dict(scene=dict(file=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()),
                groups=_groups(), reference="left", anchor="pin", expected_poses=deepcopy(_registration()))

    def review():
        return call("cad_review_step_groups", **args)

    assert review()["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(path)
    assert review()["passed"]
    for group in args["expected_poses"].values():
        for pose in group.values():
            pose[0][3] += .25
    report = review()
    assert report["absolute_failed"] == 6 and not report["passed"]
    del args["expected_poses"]
    assert review()["passed"]
    path.write_bytes(b"changed")
    assert review()["error"]["code"] == "CHECKS_NOT_PASSED"
    assert not svc.sessions

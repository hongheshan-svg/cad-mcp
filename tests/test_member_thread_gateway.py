import asyncio
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.gateway.thread_review import MemberThreadRequest
from cadmcp.learn import member_threads
from test_step_structure import sample


def prepare(tmp_path, monkeypatch):
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "workspace"))
    monkeypatch.setattr(server, "_svc", svc)
    step, pdf = tmp_path / "frame.step", tmp_path / "frame.pdf"
    step.write_bytes(sample())
    pdf.write_bytes(b"%PDF-1.4\nfixture")
    args = dict(file=str(step), pdf=str(pdf), request=dict(
        step_sha256=hashlib.sha256(step.read_bytes()).hexdigest(),
        pdf_sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(), definition="#2",
        part_no="Post", side="+y", scale=.1, landmark_mm=12, pilot_mm=5))

    def call():
        return asyncio.run(server.mcp.call_tool("cad_review_member_threads", args)).structured_content

    return svc, step, pdf, args, call


def test_member_review_paths_and_digests(tmp_path, monkeypatch):
    svc, step, pdf, args, call = prepare(tmp_path, monkeypatch)
    assert call()["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(step)
    assert call()["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(pdf)
    step.write_bytes(sample()+b" ")
    assert call()["error"]["code"] == "CHECKS_NOT_PASSED"
    step.write_bytes(sample())
    pdf.write_bytes(b"%PDF-1.4\nreplaced")
    assert call()["error"]["code"] == "CHECKS_NOT_PASSED"
    args["file"] = "relative.step"
    assert call()["error"]["code"] == "SPEC_INVALID"
    assert not svc.sessions


@pytest.mark.parametrize("status", ["empty_tail", "review_required", "not_requested"])
def test_member_review_never_releases(tmp_path, monkeypatch, status):
    svc, step, pdf, args, call = prepare(tmp_path, monkeypatch)
    svc.policy.read_allow.extend([step, pdf])
    if status != "not_requested":
        args["request"]["depth_tail_mm"] = 1

    def review(file, drawing, digest, definition, part_no, side, scale, landmark, pilot, **params):
        assert (file, drawing) == (step, pdf)
        assert (definition, part_no, side, scale, landmark, pilot) == ("#2", "Post", "+y", .1, 12, 5)
        assert params["expected_pdf_sha256"] == args["request"]["pdf_sha256"]
        assert digest == args["request"]["step_sha256"]
        assert params["depth_tail"] == args["request"].get("depth_tail_mm")
        result = dict(thread_confirmed=False, production_release=False)
        if status != "not_requested":
            result["landmark_depth"] = dict(sites=[dict(member_body=4, entry_body=9, origin_mm=[0, 1, 2],
                                                       status=status)])
        return result

    monkeypatch.setattr(member_threads, "review_member_threads", review)
    result = call()
    assert result["ok"] and result["requires_review"] and result["depth_status"] == status
    assert result["depth_checked"] == int(status != "not_requested")
    assert len(result["empty_tail_sites"]) == int(status == "empty_tail")
    assert not any(result[key] for key in ("native_executed", "drawing_verified", "thread_confirmed",
                                           "production_release"))
    assert not svc.sessions


@pytest.mark.parametrize("key,value", [("side", "y"), ("definition", "Post"), ("scale", 0),
                                      ("pilot_mm", float("inf")), ("depth_tail_mm", -1)])
def test_member_request_rejects_invalid_measurements(tmp_path, monkeypatch, key, value):
    _, _, _, args, _ = prepare(tmp_path, monkeypatch)
    args["request"][key] = value
    with pytest.raises(ValueError):
        MemberThreadRequest(**args["request"])

import asyncio
import json

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.build_retries import review_build_retries
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.gateway.server import init
from test_checked_build import begin, steps


@pytest.fixture
def failed(svc, monkeypatch):
    seq = steps()[:2]
    seq[0]["expect"] = dict(volume_mm3=100, volume_tol_mm3=1)
    request = CheckedBuild(change_id=begin(svc), steps=seq, dry_run=False)
    measured = dict(source="cad", volume_mm3=98)
    build = svc._build

    def read(spec, **kwargs):
        result = build(spec, **kwargs)
        result["measured"] = measured.copy()
        return result

    monkeypatch.setattr(svc, "_build", read)
    with pytest.raises(CadError, match="expectation failed"):
        build_checked(svc, request)
    measured["volume_mm3"] = 99
    return request, measured


def test_actual_log_trials_and_execution_are_distinct_and_read_only(svc, failed):
    req, _ = failed
    s = svc._session()
    s.log("private", {"file": "private/source.path"})
    assert review_build_retries(svc, s.id)["status"] == "no_retry"
    req.rehearse = True
    build_checked(svc, req)
    assert not svc._models()
    req.rehearse = False
    build_checked(svc, req)
    before = s.history()
    review = review_build_retries(svc, s.id)
    assert s.history() == before
    assert "private" not in json.dumps(review) and not review["production_release"]
    assert review["before"] == dict(volume_mm3=98)
    trial, executed = review["retries"]
    assert [trial["outcome"], executed["outcome"]] == ["restored", "executed"]
    assert all(r["status"] == "checks_verified" and r["after"] == dict(volume_mm3=99)
               for r in review["retries"])
    with pytest.raises(CadError):
        review_build_retries(svc, "other")
    with pytest.raises(CadError):
        review_build_retries(svc, s.id, trial["record"])


def test_mcp_uses_current_log_only(svc, failed):
    req, _ = failed
    req.rehearse = True
    build_checked(svc, req)
    api = init(svc)

    async def call(**kw):
        return (await api.call_tool("cad_review_build_retries", kw)).structured_content

    result = asyncio.run(call(change_id=req.change_id))
    assert result["status"] == "checks_verified" and result["retries"][0]["outcome"] == "restored"
    assert asyncio.run(call(change_id=req.change_id, failure_record=result["failure_record"])) == result
    assert not asyncio.run(call(change_id="other"))["ok"]


@pytest.mark.parametrize("change", ["relax", "remove", "retarget", "downstream", "spec"])
def test_same_names_do_not_establish_same_request(svc, failed, change):
    req, measured = failed
    if change == "relax":
        measured["volume_mm3"] = 98
        req.steps[0].expect.volume_tol_mm3 = 2
    elif change == "remove":
        req.steps[0].expect = None
    elif change == "retarget":
        req.steps[0].expect.volume_mm3 = 99
    elif change == "downstream":
        req.steps[1].expect = req.steps[0].expect
    else:
        req.steps[1].spec.part_no = "another-design"
    build_checked(svc, req)
    result = review_build_retries(svc, req.change_id)
    assert result["status"] == ("design_changed" if change == "spec" else "checks_changed")


def test_selection_by_log_position_and_incomplete_evidence(svc, failed):
    req, measured = failed
    first = review_build_retries(svc, req.change_id)["failure_record"]
    measured["source"] = "estimate"
    with pytest.raises(CadError):
        build_checked(svc, req)
    assert review_build_retries(svc, req.change_id, first)["status"] == "retry_failed"
    last = review_build_retries(svc, req.change_id)
    assert last["failure_record"] > first and last["before"] == dict(volume_mm3=None)
    measured["source"] = "cad"
    build_checked(svc, req)
    s = svc._session()
    record = s.history()[-1]
    report = record["result"]["report"]
    report["steps"][0]["cad"]["volume_mm3"] = 50
    s.log("checked_build", record["args"], {"report": report})
    assert review_build_retries(svc, s.id)["status"] == "unverified"
    report["change_id"] = "other"
    s.log("checked_build", record["args"], {"report": report})
    assert len(review_build_retries(svc, s.id)["retries"]) == 2


def test_never_infer_fix_from_success_without_measurement(svc, monkeypatch):
    req = CheckedBuild(change_id=begin(svc), steps=steps()[:1], dry_run=False)
    assert review_build_retries(svc, req.change_id)["status"] == "no_failure"

    def broken(*args, **kwargs):
        raise RuntimeError("private/path")

    with monkeypatch.context() as patch:
        patch.setattr(svc, "_build", broken)
        with pytest.raises(CadError):
            build_checked(svc, req)
    build_checked(svc, req)
    result = review_build_retries(svc, req.change_id)
    assert result["status"] == "unverified" and "private" not in json.dumps(result)


def test_restore_failure_stops_comparison(svc, monkeypatch, failed):
    req, _ = failed
    first = review_build_retries(svc, req.change_id)["failure_record"]

    def locked(*args):
        raise OSError("locked")

    monkeypatch.setattr(svc, "_restore_checkpoint", locked)
    req.rehearse = True
    with pytest.raises(CadError):
        build_checked(svc, req)
    for record in (first, None):
        assert review_build_retries(svc, req.change_id, record)["status"] == "restore_unconfirmed"


def test_step_comparison_requires_same_change_and_saved_digest(svc, monkeypatch):
    from cadmcp.gateway import step_change

    seq = steps()[:1]
    seq[0]["step_change"] = dict(configuration="A", basis="confirmed", edits=[],
                                  original=dict(file="private/source.step", sha256="a"*64))
    req = CheckedBuild(change_id=begin(svc), steps=seq, dry_run=False, rehearse=True)
    monkeypatch.setattr(step_change, "preflight", lambda *args: dict(status="pending_native_export"))
    checks = iter(["bad", "stale", "ok", "ok"])

    def check(svc, session, adapter, pid, change, path, measured):
        state = next(checks)
        return dict(status="mismatch" if state == "bad" else "matched", issues=[],
                    native_sha256="b"*64 if state == "stale" else _sha256(path))

    monkeypatch.setattr(step_change, "check_saved", check)
    with pytest.raises(CadError):
        build_checked(svc, req)
    build_checked(svc, req)
    build_checked(svc, req)
    req.steps[0].step_change.configuration = "B"
    build_checked(svc, req)
    result = review_build_retries(svc, req.change_id)
    assert [r["status"] for r in result["retries"]] == ["unverified", "checks_verified", "checks_changed"]
    assert result["retries"][1]["step_change"] == "matched"
    assert "private" not in json.dumps(result)


def test_registered_input_change_with_same_drawing_name(svc, monkeypatch):
    change = begin(svc)
    build_checked(svc, CheckedBuild(change_id=change, steps=steps()[:2], dry_run=False))
    seq = [dict(steps()[3], expect=dict(pdf_pages=1))]
    req = CheckedBuild(change_id=change, steps=seq, dry_run=False, rehearse=True)
    pages = iter([2, 1, 1])
    monkeypatch.setattr("cadmcp.gateway.checked_build._pages", lambda result: next(pages))
    with pytest.raises(CadError):
        build_checked(svc, req)
    build_checked(svc, req)
    with svc._models()["Base"].file.open("ab") as stream:
        stream.write(b"changed")
    build_checked(svc, req)
    review = review_build_retries(svc, change)
    assert review["before"] == {"pdf_pages": 2}
    assert review["retries"][0]["after"] == {"pdf_pages": 1}
    assert review["status"] == "design_changed"

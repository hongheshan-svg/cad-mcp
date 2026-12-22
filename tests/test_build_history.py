import asyncio
import json

import pytest

from cadmcp.errors import CadError, CHECKS_NOT_PASSED, SPEC_INVALID
from cadmcp.gateway.build_history import build_history
from cadmcp.gateway.build_retries import review_build_retries
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.gateway.server import init
from test_checked_build import begin, steps


@pytest.fixture
def journal(svc, monkeypatch):
    req = CheckedBuild(change_id=begin(svc), steps=[dict(steps()[0], expect=dict(bbox_mm=[300, 200, 15])),
                                                   *steps()[1:]], dry_run=False, rehearse=True)
    session = svc._session()
    build = svc._build
    size = [301, 198, 15]

    def measured(spec, **kwargs):
        result = build(spec, **kwargs)
        if spec.kind == "part":
            result["measured"] = dict(source="cad", bbox_mm=size)
        return result

    monkeypatch.setattr(svc, "_build", measured)
    with pytest.raises(CadError, match="expectation failed"):
        build_checked(svc, req)
    failed = len(session.history())
    session.log("other", {"file": "private/other"})
    size[:] = [300, 200, 15]
    build_checked(svc, req)
    trial = len(session.history())
    req.rehearse = False
    build_checked(svc, req)
    return session, failed, trial, len(session.history())


def test_streamed_pages_detail_and_retry_use_same_line_numbers(svc, journal, monkeypatch):
    session, failed, trial, executed = journal
    path = session.root / "changeset.jsonl"
    contents = path.read_bytes()
    monkeypatch.setattr(type(session), "history", lambda *_: pytest.fail("must not load the entire log"))
    page = build_history(svc, session.id, limit=2)
    failure, rehearsal = page["records"]
    assert failure["record"] == failed and failure["failed_step"] == 1
    assert failure["error_code"] == CHECKS_NOT_PASSED and failure["failure"]["mismatch"] == ["bbox_mm"]
    assert failure["failure"]["delta_from_expected"] == {"bbox_mm": [1, -2, 0]}
    assert failure["counts"] == dict(failed=1, blocked=3) and failure["affected_steps"] == [2, 3, 4]
    assert "steps" not in failure and "steps" not in rehearsal
    assert rehearsal["outcome"] == "restored" and rehearsal["rehearse"] is True
    assert page["next_after_record"] == trial == rehearsal["record"]
    following = build_history(svc, session.id, after_record=page["next_after_record"], limit=1)
    assert following["next_after_record"] is None
    entry, = following["records"]
    assert entry["record"] == executed and entry["outcome"] == "executed"
    detail, = build_history(svc, session.id, record=failed)["records"]
    part, assembly, _, drawing = detail["steps"]
    assert part["cad"]["bbox_mm"] == [301, 198, 15] and part["expect"]["bbox_tol_mm"] == 0
    assert assembly["depends_on_steps"] == [1] and drawing["depends_on_steps"] == [2]
    assert drawing["affected_by"] == 1
    review = review_build_retries(svc, session.id, failure["record"])
    assert [r["record"] for r in review["retries"]] == [trial, executed]
    assert not page["production_release"] and contents == path.read_bytes()


def test_page_does_not_parse_later_rows_or_decode_skipped_rows(svc, journal):
    session, failed, trial, _ = journal
    path = session.root / "changeset.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    lines[failed] = b'invalid private/source\n'
    path.write_bytes(b"".join(lines))
    assert build_history(svc, session.id, limit=1)["next_after_record"] == failed
    assert build_history(svc, session.id, record=trial)["records"][0]["record"] == trial
    with pytest.raises(CadError) as exc:
        build_history(svc, session.id, after_record=failed)
    assert exc.value.code == CHECKS_NOT_PASSED and "private" not in str(exc.value)


def test_never_echo_other_ops_external_references_or_native_paths(svc, journal):
    session, failed, _, _ = journal
    source = session.history()[failed-1]
    report = source["result"]["report"]
    report["file"] = "private/sensitive"
    row = report["steps"][0]
    row["depends_on"].append("private/external")
    row["cad"]["filename"] = "private/native"
    row["step_change"] = dict(status="mismatch", issues=["private/message"], configuration="private/path")
    session.log(source["op"], source["args"], source["result"])
    own = len(session.history())
    report["change_id"] = "other"
    session.log(source["op"], source["args"], source["result"])
    expanded = build_history(svc, session.id, record=own)
    assert expanded["records"][0]["steps"][0]["external_dependency_count"] == 1
    assert "private" not in json.dumps(expanded)
    assert build_history(svc, session.id, after_record=own)["records"] == []
    for number in (1, own+1, own+2):
        with pytest.raises(CadError, match=SPEC_INVALID):
            build_history(svc, session.id, record=number)
    with pytest.raises(CadError, match=SPEC_INVALID):
        build_history(svc, "other")


@pytest.mark.parametrize("kwargs", [dict(limit=0), dict(limit=51), dict(limit=True), dict(after_record=-1),
                                    dict(record=0), dict(record=True), dict(record=1, after_record=1)])
def test_bounds(svc, kwargs):
    with pytest.raises(CadError, match=SPEC_INVALID):
        build_history(svc, begin(svc), **kwargs)


def test_empty_dry_run_and_batch_restore_error(svc, monkeypatch):
    req = CheckedBuild(change_id=begin(svc), steps=steps()[:1])
    build_checked(svc, req)
    assert build_history(svc, req.change_id)["records"] == []

    def locked(*args):
        raise OSError("private/locked")

    monkeypatch.setattr(svc, "_restore_checkpoint", locked)
    req.dry_run, req.rehearse = False, True
    with pytest.raises(CadError):
        build_checked(svc, req)
    item, = build_history(svc, req.change_id)["records"]
    assert item["outcome"] == "restore_unconfirmed" and item["phase"] == "rehearsal_restore"
    assert item["failed_step"] is None and "private" not in json.dumps(item)


def test_mcp_build_history(svc, journal):
    session, failed, _, _ = journal
    api = init(svc)

    async def call(**kw):
        return (await api.call_tool("cad_build_history", {"change_id": session.id, **kw})).structured_content

    page = asyncio.run(call(limit=1))
    assert page["next_after_record"] == failed
    assert len(asyncio.run(call(record=failed))["records"][0]["steps"]) == 4
    assert not asyncio.run(call(limit=51))["ok"]

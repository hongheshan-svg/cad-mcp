"""Cancellation and replay must preserve both receipts and their rollback target."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from cadmcp.errors import CadError, CHECKS_NOT_PASSED
from cadmcp.gateway import drawing_pool, server
from cadmcp.gateway.jobs import JobCancelled
from project_queue_stress import jobs
from test_job_cancellation import queue as queue


@pytest.fixture
def batch(svc, monkeypatch):
    svc.change_begin("Boundaries")
    monkeypatch.setattr(drawing_pool, "_available",
                        lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    return list(jobs(1))


@pytest.mark.parametrize("reuse", [False, True])
def test_first_document_cancel_does_not_reuse_a_rolled_back_checkpoint(svc, batch, monkeypatch, reuse):
    session = svc._session()
    pool = svc.drawing_pool
    with pytest.raises(JobCancelled) as stop:
        pool.run(svc, batch, cancelled=lambda: len(session.checkpoints) == 2)
    details = stop.value.details
    assert details["checkpoint"] == 1 and details["completed"] == 0
    journal = Path(details["progress"])
    raw = journal.read_bytes()
    svc.rollback(0)
    if reuse:
        # Even another project's checkpoint with the same label and number
        # does not restore the original rollback target.
        (session.work / "other.txt").write_text("another project")
        assert svc.checkpoint("before project drawings")["checkpoint"] == 1
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(svc, "build", build)
    with pytest.raises(CadError, match="checkpoint") as rejection:
        pool.run(svc, batch, resume=True)
    assert rejection.value.code == CHECKS_NOT_PASSED
    build.assert_not_called()
    assert not svc._models() and journal.read_bytes() == raw


def test_cancel_after_review_cannot_report_changed_drawing_as_verified(svc, queue, monkeypatch):
    batch = list(jobs(1))
    review = svc.prepare_review

    def replace_last(**kwargs):
        result = review(**kwargs)
        model = svc._models()[svc._name_of(batch[0].drawing)]
        model.file.write_bytes(b"changed after capture")
        server.cad_job_cancel(queue.running().id)
        return result

    monkeypatch.setattr(svc, "prepare_review", replace_last)
    record = queue.wait(server.cad_draw_parallel(batch)["job_id"])
    assert record["cancel_requested"] and not record["cancel_effective"] and record["status"] == "failed"
    error = record["result"]["error"]
    assert error["code"] == CHECKS_NOT_PASSED and "saved model changed" in error["message"]
    assert "last_verified" not in error.get("details", {})
    journal, = svc._session().root.glob("project-*.json")
    assert json.loads(journal.read_bytes())["stage"] == "verification_failed"
    retry = queue.wait(server.cad_draw_parallel(batch, resume=True)["job_id"])
    assert retry["status"] == "failed" and retry["result"]["error"]["code"] == CHECKS_NOT_PASSED


def test_zero_receipt_cancel_can_resume_once_against_its_own_checkpoint(svc, batch, monkeypatch):
    session = svc._session()
    pool = svc.drawing_pool
    with pytest.raises(JobCancelled) as stop:
        pool.run(svc, batch, cancelled=lambda: len(session.checkpoints) > 1)
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(svc, "build", build)
    result = pool.run(svc, batch, resume=True)
    assert result["resumed"] == 0 and result["checkpoint"] == stop.value.details["checkpoint"]
    assert len(session.checkpoints) == 2 and build.call_count == 2
    with pytest.raises(CadError, match="complete"):
        pool.run(svc, batch, resume=True)
    assert build.call_count == 2


def test_resume_rechecks_receipts_after_planning_before_building(svc, batch, monkeypatch):
    pool = svc.drawing_pool
    with pytest.raises(JobCancelled) as stop:
        pool.run(svc, batch, cancelled=lambda: bool(svc._models()))
    receipt = stop.value.details["last_verified"]
    assert receipt["name"] == batch[0].part.name
    plan = pool.plan

    def change_part(*args, **kwargs):
        result = plan(*args, **kwargs)
        svc._models()[receipt["name"]].file.write_bytes(b"edited while planning")
        return result

    build = Mock(wraps=svc.build)
    monkeypatch.setattr(pool, "plan", change_part)
    monkeypatch.setattr(svc, "build", build)
    with pytest.raises(CadError, match="saved model changed"):
        pool.run(svc, batch, resume=True)
    build.assert_not_called()

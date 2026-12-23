"""Offline cancellation across the job thread, service thread and drawing planner."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from cadmcp.errors import CadError, TARGET_BUSY
from cadmcp.gateway import drawing_pool, server
from cadmcp.gateway.jobs import JobManager
from cadmcp.gateway.project_recovery import read_header
from project_queue_stress import jobs


@pytest.fixture
def queue(svc, monkeypatch):
    svc.change_begin("Cancel")
    manager = JobManager(result_memory_bytes=1)
    monkeypatch.setattr(server, "_svc", svc)
    monkeypatch.setattr(server, "_jobs", manager)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(server, "_service_thread", worker)
        yield manager


def test_background_stop_finishes_active_document_and_resumes_once(queue, svc, monkeypatch):
    batch = list(jobs(2))
    started, release = Event(), Event()
    build, calls = svc.build, []

    def write(spec):
        calls.append(svc._name_of(spec))
        started.set()
        assert release.wait(10)
        return build(spec)

    monkeypatch.setattr(svc, "build", write)
    monkeypatch.setattr(server, "JOB_STATUS_WAIT_S", 0)  # 任务做到一半时查状态，不等
    key = server.cad_draw_parallel(batch)["job_id"]
    try:
        assert started.wait(5)
        request = server.cad_job_cancel(key)
        assert request["status"] == "running" and request["cancel_requested"]
        assert not request["cancel_effective"] and "result" not in server.cad_job_status(key)
        assert server.cad_draw_parallel(batch)["error"]["code"] == TARGET_BUSY
    finally:
        release.set()

    stopped = queue.wait(key)
    assert stopped["status"] == "cancelled" and stopped["cancel_effective"]
    assert not stopped["result"]["ok"] and server.cad_job_cancel(key)["status"] == "cancelled"
    details = stopped["result"]["error"]["details"]
    journal = Path(details["progress"])
    raw = journal.read_bytes()
    saved = json.loads(raw)
    first, = saved["completed"]
    assert calls == [first["name"]] and saved["stage"] == "cancelled"
    assert saved["checkpoint"] == details["checkpoint"] and details["change_id"] == svc.current
    assert details["last_verified"] == {k: first[k] for k in ("name", "kind", "sha256")}
    assert details["completed"] == 1 and details["remaining"] == 3
    assert details["resume"] and not details["rolled_back"] and details["boundary"] == batch[1].part.name

    # Stopping again while re-planning must not overwrite the previous journal.
    with monkeypatch.context() as patch:
        plan = drawing_pool._prepare

        def cancel_plan(*args):
            server.cad_job_cancel(queue.running().id)
            return plan(*args)

        patch.setattr(drawing_pool, "_prepare", cancel_plan)
        again = queue.wait(server.cad_draw_parallel(batch, resume=True)["job_id"])
        assert again["status"] == "cancelled" and journal.read_bytes() == raw
        assert again["result"]["error"]["details"]["last_verified"] == details["last_verified"]

    resumed = queue.wait(server.cad_draw_parallel(batch, resume=True)["job_id"])
    assert resumed["status"] == "done" and resumed["result"]["resumed"] == 1
    assert calls == [first["name"], *saved["remaining"]]


def test_final_planning_batch_cancelled_before_pinning_cad(queue, svc, monkeypatch):
    plan = drawing_pool._prepare

    def cancel_plan(*args):
        server.cad_job_cancel(queue.running().id)
        return plan(*args)

    monkeypatch.setattr(drawing_pool, "_prepare", cancel_plan)
    pin = Mock(return_value=nullcontext(345))
    monkeypatch.setattr(svc._target().adapter, "single_project", pin, raising=False)
    stopped = queue.wait(server.cad_draw_parallel(list(jobs(1)))["job_id"])
    pin.assert_not_called()
    assert stopped["status"] == "cancelled"
    details = stopped["result"]["error"]["details"]
    assert details["boundary"] == "planning" and details["planned"] == 1 and not details["resume"]
    assert "progress" not in details and not svc._models() and not list(svc._session().root.glob("project-*.json"))


@pytest.mark.parametrize("unload_failed", [False, True])
def test_cancel_during_unload_requires_verified_receipt(queue, svc, monkeypatch, unload_failed):
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(345), raising=False)
    monkeypatch.setattr(adapter, "project_host_identity", lambda: dict(pid=345, started=12), raising=False)

    def unload(paths):
        server.cad_job_cancel(queue.running().id)
        if unload_failed:
            raise CadError(TARGET_BUSY, "unconfirmed unload")

    monkeypatch.setattr(adapter, "unload_generated", unload)
    record = queue.wait(server.cad_draw_parallel(list(jobs(1)))["job_id"])
    assert record["cancel_requested"]
    error = record["result"]["error"]
    if unload_failed:
        assert record["status"] == "failed" and not record["cancel_effective"]
        assert error["message"] == "unconfirmed unload"
        journal, = svc._session().root.glob("project-*.json")
        assert json.loads(journal.read_bytes())["stage"] == "pending_verification"
    else:
        assert record["status"] == "cancelled" and record["cancel_effective"]
        ticket = error["details"]["project_recovery"]
        assert read_header(svc.policy, ticket)["change_id"] == svc.current


@pytest.mark.parametrize("outcome", ["done", "failed"])
def test_uninterruptible_result_wins_over_request(queue, outcome):
    def run():
        server.cad_job_cancel(queue.running().id)
        if outcome == "failed":
            raise CadError(TARGET_BUSY, "stopped at project boundary")
        return {"ok": True}

    record = queue.wait(queue.submit("write", {}, run)["job_id"])
    assert record["status"] == outcome and record["cancel_requested"] and not record["cancel_effective"]
    assert record["result"]["ok"] == (outcome == "done")

import gc
import threading
import weakref

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.jobs import JobManager


class Project:
    pass


def submit_project(manager, outcome):
    project = Project()

    def run():
        if outcome == "error":
            raise RuntimeError("native failure")
        if outcome == "cad_error":
            raise CadError("NATIVE_ERROR", "build failed")
        return {"ok": outcome == "done", "project_type": type(project).__name__}

    submitted = manager.submit("cad_draw_parallel", {"count": 2000}, run)
    return submitted["job_id"], weakref.ref(project)


@pytest.mark.parametrize("outcome", ["done", "failed", "error", "cad_error"])
def test_history_releases_project_but_keeps_result(outcome):
    manager = JobManager()
    job_id, project = submit_project(manager, outcome)
    record = manager.wait(job_id)
    gc.collect()
    assert project() is None
    assert record["status"] == ("done" if outcome == "done" else "failed")
    assert record["result"]["ok"] is (outcome == "done")
    assert record["args"] == {"count": 2000}


def test_cancel_releases_queued_project_before_worker_returns_and_bounds_history():
    manager = JobManager(keep=2)
    started, resume = threading.Event(), threading.Event()

    def block():
        started.set()
        assert resume.wait(10)
        return {"ok": True}

    first = manager.submit("build", {}, block)["job_id"]
    try:
        assert started.wait(5)
        assert manager.cancel(first)["status"] == "running"
        assert manager.running().cancel_requested
        for _ in range(4):
            job_id, project = submit_project(manager, "done")
            assert manager.cancel(job_id)["status"] == "cancelled"
            assert project() is None
        assert len(manager.status()["jobs"]) == 3
        queued = [submit_project(manager, "done") for _ in range(5)]
        assert all(ref() is not None for _, ref in queued)
    finally:
        resume.set()
    assert manager.wait(queued[-1][0])["status"] == "done"
    assert all(ref() is None for _, ref in queued)
    assert [job["job_id"] for job in manager.status()["jobs"]] == [key for key, _ in queued[-2:]]
    assert manager.running() is None


def test_large_job_result_survives_concurrent_read_and_eviction(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from cadmcp.gateway.jobs import _Result

    manager = JobManager(keep=1, result_memory_bytes=1)
    payload = {"ok": True, "created": [{"name": f"零件{i}"} for i in range(2000)]}
    first = manager.submit("cad_draw_parallel", {}, lambda: payload)["job_id"]
    assert manager.wait(first)["result"] == payload
    stream = manager._jobs[first].result._file
    assert stream is not None
    manager.status(first)["result"]["created"].clear()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(row["result"] == payload for row in pool.map(manager.status, [first] * 8))
        reading, release = threading.Event(), threading.Event()
        original = _Result.read

        def slow_read(self):
            if self._file is stream:
                reading.set()
                assert release.wait(5)
            return original(self)

        monkeypatch.setattr(_Result, "read", slow_read)
        pending = pool.submit(manager.status, first)
        try:
            assert reading.wait(3)
            assert "result" not in manager.status()["jobs"][0]
            second = manager.submit("next", {}, lambda: {"ok": True})["job_id"]
            assert manager.wait(second, timeout=3)["status"] == "done"
            assert not stream.closed
        finally:
            release.set()
        assert pending.result()["result"] == payload
    gc.collect()
    assert stream.closed


def test_temporary_storage_failure_preserves_history_and_worker(monkeypatch):
    def no_space(**kwargs):
        raise OSError("no space")

    monkeypatch.setattr("cadmcp.gateway.jobs.tempfile.TemporaryFile", no_space)
    manager = JobManager(result_memory_bytes=1)
    for response in ({"ok": False, "details": ["校验失败"] * 1000}, {"ok": True}):
        job_id = manager.submit("build", {}, lambda: response)["job_id"]
        assert manager.wait(job_id)["result"] == response
        assert manager.status(job_id)["result"] == response


def test_idle_worker_restarts_with_previous_result_available():
    manager = JobManager(result_memory_bytes=0)
    first = manager.submit("build", {}, lambda: {"ok": True})["job_id"]
    worker = manager._worker
    assert manager.wait(first)["status"] == "done"
    worker.join(timeout=8)
    assert not worker.is_alive()
    assert manager._worker is None
    second = manager.submit("review", {}, lambda: {"ok": True})["job_id"]
    assert manager.wait(second)["status"] == "done"
    assert manager.status(first)["result"] == {"ok": True}

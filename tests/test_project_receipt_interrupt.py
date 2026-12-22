"""Recover verified documents when publishing their queue receipts is interrupted."""
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from cadmcp.adapters.mock import MockAdapter
from cadmcp.errors import CHECKS_NOT_PASSED, TARGET_BUSY, CadError
from cadmcp.gateway import drawing_pool, project_progress
from cadmcp.gateway.jobs import JobCancelled
from cadmcp.gateway.project_recovery import read_header, restore_project
from cadmcp.gateway.service import CadService
from project_queue_stress import jobs


@pytest.fixture
def batch(svc, monkeypatch):
    svc.change_begin("ReceiptInterrupt")
    monkeypatch.setattr(drawing_pool, "_available",
                        lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    return list(jobs(2))


def _interrupt(svc, patch, suffix, failure, *, change_file=False, persistent=False):
    replace = project_progress.os.replace
    hits = []

    def interrupted(src, dest):
        path = Path(dest)
        if (len(svc._models()) == 2 and path.name.startswith("project-") and path.suffix == suffix
                and (persistent or not hits)):
            if suffix == ".json" and json.loads(Path(src).read_bytes())["stage"] == "pending_verification":
                return replace(src, dest)
            hits.append(path)
            if change_file:
                next(iter(svc._models().values())).file.write_bytes(b"different bytes")
            raise failure("interrupted receipt write")
        return replace(src, dest)

    patch.setattr(project_progress.os, "replace", interrupted)
    return hits


@pytest.mark.parametrize("suffix,failure", [(".receipts", OSError), (".json", OSError), (".json", MemoryError)])
def test_receipt_interruption_preserves_verified_prefix_across_restart(svc, batch, monkeypatch, suffix, failure):
    monkeypatch.setattr(project_progress, "_PAGE_SIZE", 2)
    monkeypatch.setattr(MockAdapter, "single_project", lambda self: nullcontext(345), raising=False)
    monkeypatch.setattr(MockAdapter, "project_host_identity", lambda self: dict(pid=345, started=123), raising=False)
    hits = _interrupt(svc, monkeypatch, suffix, failure)
    with pytest.raises(CadError) as pause:
        svc.drawing_pool.run(svc, batch)
    details = pause.value.details
    assert len(hits) == 1 and pause.value.code == TARGET_BUSY and not isinstance(pause.value, JobCancelled)
    assert details["resume"] and details["completed"] == details["remaining"] == 2
    assert details["last_verified"]["name"] == batch[1].part.name
    journal = json.loads(Path(details["progress"]).read_bytes())
    assert journal["stage"] == "receipt_interrupted"
    assert [r["name"] for r in journal["completed"]] == [job.part.name for job in batch]
    ticket = details["project_recovery"]
    fresh = CadService.from_config(None, None, str(svc.policy.workspace_root))
    restore_project(fresh, ticket, read_header(fresh.policy, ticket))
    build = Mock(wraps=fresh.build)
    monkeypatch.setattr(fresh, "build", build)
    with pytest.raises(JobCancelled) as stopped:
        fresh.drawing_pool.run(fresh, batch, resume=True, cancelled=lambda: len(fresh._models()) == 3)
    assert stopped.value.details["completed"] == 3
    build.assert_called_once_with(batch[0].drawing)


def test_retrying_a_pending_close_cannot_leave_a_second_pending_receipt(svc, batch, monkeypatch):
    pool = svc.drawing_pool
    adapter = svc._target().adapter
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(svc, "build", build)
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "unload_generated", Mock(side_effect=[None, RuntimeError("interrupted close")]))
        with pytest.raises(RuntimeError, match="interrupted close"):
            pool.run(svc, batch)
    with monkeypatch.context() as patch:
        _interrupt(svc, patch, ".json", OSError)
        with pytest.raises(CadError) as pause:
            pool.run(svc, batch, resume=True)
    assert pause.value.details["completed"] == 2 and not pool._pending
    result = pool.run(svc, batch, resume=True)
    assert result["resumed"] == 2 and build.call_count == 4


@pytest.mark.parametrize("fault", ["changed", "persistent"])
def test_no_recovery_ticket_for_changed_or_undurable_receipts(svc, batch, monkeypatch, fault):
    _interrupt(svc, monkeypatch, ".json", OSError, change_file=fault == "changed", persistent=fault == "persistent")
    with pytest.raises(CadError) as error:
        svc.drawing_pool.run(svc, batch)
    assert error.value.code == CHECKS_NOT_PASSED
    assert not (error.value.details or {}).get("resume")
    assert not (error.value.details or {}).get("project_recovery")
    assert len(svc._models()) == 2

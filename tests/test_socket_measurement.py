from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import ProjectDrawings


def test_readback_reserve_and_exclusive_worker_limit(monkeypatch):
    pool = ProjectDrawings(dict(native_step_mb=512))
    adapter = SimpleNamespace(memory_reserve_mb=5200, memory_hard_limit_mb=2048,
                              memory_status=lambda: dict(hard_limit_mb=2048, committed_mb=1536))
    available = dict(available_ram_mb=9000, available_commit_mb=5711)
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: available)
    with pytest.raises(CadError) as error:
        pool.require_document_headroom(adapter)
    assert error.value.details["required_available_mb"] == 5712
    available["available_commit_mb"] += 1
    with pytest.raises(CadError) as error:
        pool.require_document_headroom(adapter)
    assert error.value.details["hard_limit_mb"] == 2048
    adapter.memory_hard_limit_mb = 0
    pool.require_document_headroom(adapter)

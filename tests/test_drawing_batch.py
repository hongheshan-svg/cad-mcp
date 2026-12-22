from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cadmcp.adapters.solidworks import parallel
from cadmcp.errors import CadError


@pytest.mark.parametrize("pid,docs,exited,close", [(7, 0, None, 1), (8, 0, None, 0), (7, 1, None, 0), (7, 0, 0, 0)])
def test_exit_only_own_empty_process(tmp_path, monkeypatch, pid, docs, exited, close):
    path = tmp_path / "SLDWORKS.exe"
    path.touch()
    app = Mock()
    app.GetProcessID.return_value = pid
    app.GetDocumentCount.return_value = docs
    adapter = SimpleNamespace(process=SimpleNamespace(pid=7, poll=lambda: exited), sw=SimpleNamespace(_app=app))
    monkeypatch.setattr(parallel, "_PrivateAdapter", lambda *args: adapter)
    monkeypatch.setattr(parallel, "require_headroom", lambda mb: None)
    with pytest.raises(RuntimeError, match="drawing failed"):
        with parallel.private_worker(path, required_mb=7680):
            raise RuntimeError("drawing failed")
    assert app.ExitApp.call_count == close


@pytest.mark.parametrize("pid,docs,rev", [(9, 0, "32.5"), (7, 1, "32.5"), (7, 0, "31.5")])
def test_bad_registration_rejected_before_use(monkeypatch, pid, docs, rev):
    app = Mock()
    app.GetProcessID.return_value = pid
    app.GetDocumentCount.return_value = docs
    app.RevisionNumber.return_value = rev
    server = SimpleNamespace(pid=7, poll=lambda: None)
    monkeypatch.setattr(parallel, "_api_library", lambda v: None)
    monkeypatch.setattr(parallel, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(parallel, "_new_server", lambda path, timeout: (server, app))
    adapter = SimpleNamespace(process=None, version="2024", executable=None, timeout=10)
    with pytest.raises(CadError, match="unexpected process"):
        parallel._PrivateAdapter._connect(adapter)
    with pytest.raises(CadError, match="cannot reconnect"):
        parallel._PrivateAdapter._connect(adapter)
    app.ExitApp.assert_not_called()

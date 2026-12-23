"""以管理员权限打开时换成普通权限重开，且不会反复重开。"""
import subprocess
import sys

import pytest

from cadmcp import win_processes
from cadmcp.desktop import app


def test_reopens_once_through_explorer(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(app.sys, "platform", "win32")
    monkeypatch.setattr(app.licensing, "is_packaged", lambda: True)
    monkeypatch.setattr(app, "log_path", lambda: tmp_path / "logs" / "cadmcp.log")
    monkeypatch.setattr(app, "program_path", lambda: tmp_path / "CadMCP.exe")
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    monkeypatch.setattr(subprocess, "Popen", lambda command: started.append(command))
    monkeypatch.setattr(win_processes, "elevated_by_uac", lambda: False)
    assert not app._reopen_unelevated() and not started
    monkeypatch.setattr(win_processes, "elevated_by_uac", lambda: True)
    assert app._reopen_unelevated() and "explorer.exe" in started[0][0] and started[0][1].endswith("CadMCP.exe")
    assert not app._reopen_unelevated() and len(started) == 1  # 重开后仍是管理员：不再循环


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 系统接口")
def test_elevation_query_works():
    assert win_processes.elevated_by_uac() in (True, False)

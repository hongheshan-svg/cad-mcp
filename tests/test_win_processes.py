"""进程列表直接用系统接口查，不依赖 tasklist / WMI。"""
import ctypes
import os
import subprocess
import sys

import pytest

from cadmcp import win_processes
from cadmcp.adapters.solidworks import memory
from cadmcp.errors import CadError


def test_entry_layout_matches_windows_64bit():
    assert ctypes.sizeof(ctypes.c_void_p) == 8
    fields = win_processes._Entry
    assert (fields.pid.offset, fields.heap.offset, fields.parent.offset, fields.flags.offset, fields.name.offset) == \
        (8, 16, 32, 40, 44)
    if sys.platform == "win32":  # wchar 在 Windows 上为 2 字节
        assert ctypes.sizeof(fields) == 568


def test_cad_processes_filters_and_reports_reason(monkeypatch):
    monkeypatch.setattr(win_processes, "process_images", lambda: {4: "system", 42: "sldworks.exe", 43: "xtop.exe"})
    assert memory.cad_processes() == {42: "sldworks.exe", 43: "xtop.exe"}

    def denied():
        raise OSError("拒绝访问")

    monkeypatch.setattr(win_processes, "process_images", denied)
    with pytest.raises(CadError, match="拒绝访问"):
        memory.cad_processes()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 系统接口")
def test_lists_real_processes_without_spawning(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("不应启动外部程序")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    images = win_processes.process_images()
    assert images[os.getpid()].startswith("python") and len(images) > 5

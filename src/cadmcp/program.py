"""当前程序在哪、怎样另起自己的子进程。安装包里没有独立的 Python，子进程只能由程序自己带参数启动。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from .licensing import is_packaged

STEP_WORKER = "step-worker"


def program_path() -> Path:
    """当前进程的可执行文件。Nuitka 编译后 sys.executable 指向安装目录里并不存在的 python，不能用。"""
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        buf = ctypes.create_unicode_buffer(32768)
        ctypes.windll.kernel32.GetModuleFileNameW(None, buf, len(buf))
        return Path(buf.value)
    if sys.platform == "darwin":
        import ctypes  # noqa: PLC0415
        buf, size = ctypes.create_string_buffer(4096), ctypes.c_uint32(4096)
        ctypes.CDLL(None)._NSGetExecutablePath(buf, ctypes.byref(size))
        return Path(os.fsdecode(buf.value)).resolve()
    return Path(os.readlink("/proc/self/exe"))


def step_worker_command() -> list[str]:
    """几何检查子进程的命令：从标准输入收请求，结果写标准输出。"""
    if not is_packaged():
        return [sys.executable, "-P", "-m", "cadmcp.gateway.step_review"]
    exe = program_path()
    console = exe.with_name("cadmcp-cli.exe")
    return [str(console if sys.platform == "win32" and console.is_file() else exe), STEP_WORKER]

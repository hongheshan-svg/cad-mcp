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


def cli_name() -> str:
    """给人看的命令名。Windows 安装目录里 cadmcp 会被解析成图形程序 CadMCP.exe，签署问答要用控制台版本。"""
    return "cadmcp-cli.exe" if sys.platform == "win32" and is_packaged() else "cadmcp"


def step_worker_command() -> list[str]:
    """几何检查子进程的命令：从标准输入收请求，结果写标准输出。"""
    if not is_packaged():
        return [sys.executable, "-P", "-m", "cadmcp.gateway.step_review"]
    exe = program_path()
    console = exe.with_name("cadmcp-cli.exe")
    return [str(console if sys.platform == "win32" and console.is_file() else exe), STEP_WORKER]


def external_env() -> dict[str, str]:
    """启动 SolidWorks 等别的程序用的环境。安装版的 Qt 支持代码把安装目录放在 PATH 最前面，
    别的程序继承后可能加载这里的运行库：版本不一定对，还占住文件，升级时替换不了。"""
    env = dict(os.environ)
    if not is_packaged():
        return env
    # realpath 会展开 8.3 短名：Nuitka 放进 PATH 的是 C:\\PROGRA~1\\CadMCP 这种写法
    real = lambda p: os.path.normcase(os.path.realpath(p))  # noqa: E731
    own = real(program_path().parent)

    def ours(entry: str) -> bool:
        entry = entry.strip('"')
        path = real(entry) if os.path.isabs(entry) else ""
        return path == own or path.startswith(own + os.sep)

    for key in [k for k in env if k.upper() == "PATH"]:
        env[key] = os.pathsep.join(entry for entry in env[key].split(os.pathsep) if not ours(entry))
    return {k: v for k, v in env.items() if not ours(v)}  # Qt 插件目录等单个路径的变量

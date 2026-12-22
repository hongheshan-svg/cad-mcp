"""几何内核门面（OpenCascade，经 OCP 绑定）。

OCP 为可选依赖（`uv sync --extra step`），模块导入时不要求已安装，调用时才延迟导入。
本包每个对外函数都先调 `require()`：它同时负责把内核的控制台输出关掉（见 `_silence`）。
"""
from __future__ import annotations

import threading

from ..errors import CAPABILITY_UNSUPPORTED, CadError

INSTALL_HINT = "安装几何内核：uv sync --extra step（pip install cadquery-ocp-novtk==8.0.1.1.0）"
# Linux 版内核的动态库依赖系统的 libGL.so.1、libX11.so.6（无图形环境的服务器上常缺）
LOAD_HINT = "按报错补齐缺的系统库后重试；Debian / Ubuntu 无图形环境：apt install libgl1 libx11-6"

_silence_lock = threading.Lock()
_silenced = False


def _load_error() -> ImportError | None:
    try:
        import OCP  # noqa: F401
    except ImportError as exc:
        return exc
    return None


def _silence() -> None:
    """去掉 OCCT 默认消息器的打印器（进程内全局，只做一次）。

    OCCT 的读写统计、解析报错都经 Message::DefaultMessenger 打到 stdout，会污染 MCP stdio 传输。
    只影响 OCCT 自己的消息，Python logging 不受影响；失败原因由调用处转成 CadError。
    """
    global _silenced
    if _silenced:
        return
    with _silence_lock:
        if not _silenced:
            from OCP.Message import Message

            Message.DefaultMessenger_s().ChangePrinters().Clear()
            _silenced = True


def require() -> None:
    """内核用不了时抛 CAPABILITY_UNSUPPORTED（没装和装了加载不了分开报）；能用则确保它不往 stdout 打印。"""
    exc = _load_error()
    if exc is None:
        _silence()
    elif isinstance(exc, ModuleNotFoundError) and exc.name == "OCP":
        raise CadError(CAPABILITY_UNSUPPORTED, "几何内核（OpenCascade/OCP）未安装", hint=INSTALL_HINT)
    else:
        raise CadError(CAPABILITY_UNSUPPORTED, f"几何内核（OpenCascade/OCP）已安装但加载失败：{exc}", hint=LOAD_HINT)

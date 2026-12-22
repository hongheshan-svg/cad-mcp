"""同一台电脑上只允许一个 cad-mcp 进程驱动真实 CAD。

SolidWorks / Inventor / Solid Edge / CATIA 经 COM、Creo 经 Creoson 驱动同一个 CAD 会话：托盘里的 HTTP 服务和
客户端各自以 stdio 拉起的进程同时去驱动，会互相抢活动文档、打断重建。第一个配置了真实 CAD 目标的进程拿到
“CAD 所有权”（操作系统文件锁，进程退出自动释放），其后的进程只保留模拟目标，真实目标标为不可用并提示改连
持有者（托盘程序）的本机 HTTP 地址。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_held: Any = None  # 本进程持有的锁文件句柄（保持打开 = 持有）


def lock_path() -> Path:
    from ..licensing import config_dir
    return config_dir() / "cad-owner.lock"


def info_path() -> Path:  # 持有者说明另存（Windows 锁住的字节别的进程读不了）
    return lock_path().with_suffix(".json")


def _try_lock(f) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def holder() -> dict[str, Any]:
    """当前持有者的说明（pid、方式、本机地址）；读不到返回 {}。"""
    try:
        return json.loads(info_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def held_here() -> bool:
    """Whether this interpreter already owns the machine's CAD lock."""
    return _held is not None


def acquire(mode: str, url: str = "") -> bool:
    """尝试取得 CAD 所有权。mode = tray | stdio | http；url 为持有者的本机接入地址（不含令牌）。重复调用幂等。"""
    global _held
    if _held is not None:
        return True
    p = lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p, "a+", encoding="utf-8")  # noqa: SIM115  保持打开即持有
    if not _try_lock(f):
        f.close()
        return False
    info_path().write_text(json.dumps({"pid": os.getpid(), "mode": mode, "url": url}, ensure_ascii=False),
                           encoding="utf-8")
    _held = f
    return True


def release() -> None:
    global _held
    if _held is not None:
        try:
            _held.close()
        finally:
            _held = None


def busy_message() -> str:
    h = holder()
    who = "托盘程序" if h.get("mode") == "tray" else f"另一个 cad-mcp 进程（{h.get('mode', '?')}）"
    pid = f"，PID {h['pid']}" if h.get("pid") else ""
    url = h.get("url") or ""
    how = (f"请把客户端改连 {url}/<令牌>（完整地址见 CadMCP“客户端接入”页）" if url
           else "请关闭另一个进程，或把客户端改连托盘程序的本机 HTTP 地址（见 CadMCP“客户端接入”页）")
    return f"真实 CAD 已由{who}驱动{pid}；同一台电脑只能有一个进程驱动 CAD。{how}"

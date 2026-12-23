"""AI 工具调用记录：写日志，并给桌面界面显示“正在做什么”。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Call:
    number: int
    tool: str           # 工具名，如 cad_build_part
    subject: str        # 做的是什么，如零件名；没有就是空
    started: float      # time.time()
    seconds: float = 0.0
    ok: bool | None = None  # None = 还在执行
    error: str = ""     # 失败时的错误码和说明


def running() -> list[Call]:
    """正在执行或排队的调用，最早的在前。"""
    return []


def recent(limit: int = 20) -> list[Call]:
    """最近结束的调用，最新的在前。"""
    return []

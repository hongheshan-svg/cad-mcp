"""AI 工具调用记录：写日志，并给桌面界面显示“正在做什么”。

每次调用记开始和结束两行：第几次、工具、做的是什么、用时、结果。失败时连错误码、说明、提示、详情一起记。
详细日志打开时（cadmcp 日志级别 DEBUG）再记入参和返回内容，过长的截断。"""
from __future__ import annotations

import functools
import itertools
import json
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

log = logging.getLogger("cadmcp.call")
ARGS_LIMIT, RESULT_LIMIT, ERROR_LIMIT = 6000, 3000, 6000
_POLLING = {"cad_job_status"}  # 每几秒问一次：只在详细日志里记，不进“最近调用”
_SUBJECTS = ("name", "project", "names", "target", "method", "path", "change_id", "job_id")


@dataclass(frozen=True)
class Call:
    number: int
    tool: str           # 工具名，如 cad_build_part
    subject: str        # 做的是什么，如零件名；没有就是空
    started: float      # time.time()
    seconds: float = 0.0
    ok: bool | None = None  # None = 还在执行
    error: str = ""     # 失败时的错误码和说明


_lock = threading.Lock()
_numbers = itertools.count(1)
_running: dict[int, Call] = {}
_recent: deque[Call] = deque(maxlen=50)


def running() -> list[Call]:
    """正在执行或排队的调用，最早的在前。"""
    now = time.time()
    with _lock:
        return [replace(c, seconds=max(0.0, now - c.started)) for c in _running.values()]


def recent(limit: int = 20) -> list[Call]:
    """最近结束的调用，最新的在前。"""
    with _lock:
        return list(_recent)[-limit:][::-1] if limit > 0 else []


def _plain(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    return dump(mode="json", exclude_unset=True) if dump else str(value)


def text(value: Any, limit: int) -> str:
    """一行内容，过长截断。记日志不能影响调用本身，转不了就写明原因。"""
    try:
        line = json.dumps(value, ensure_ascii=False, default=_plain, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        return f"（内容写不出来：{type(exc).__name__}）"
    return line if len(line) <= limit else f"{line[:limit]}…（共 {len(line)} 字，已截断）"


def _subject(arguments: dict[str, Any]) -> str:
    for value in (arguments.get("spec"), arguments.get("request"), arguments):
        for key in _SUBJECTS:
            found = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
            if isinstance(found, str) and found:
                return found[:80]
            if isinstance(found, (list, tuple)) and found:
                return "、".join(map(str, found[:5]))[:80]
    return ""


def _failure(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict) or result.get("ok") is not False:
        return None
    error = result.get("error")
    return error if isinstance(error, dict) else {"message": str(error or "未通过")}


def record(tool: str, arguments: dict[str, Any], run: Callable[[], Any], *, note: str = "") -> Any:
    """执行 run 并记录。返回值和异常原样交回。"""
    with _lock:
        call = Call(next(_numbers), tool, _subject(arguments), time.time())
        _running[call.number] = call
    quiet = tool in _POLLING
    level = logging.DEBUG if quiet else logging.INFO
    title = f"#{call.number} {tool}" + (f"「{call.subject}」" if call.subject else "")
    log.log(level, "%s 开始%s", title, note)
    if log.isEnabledFor(logging.DEBUG) and arguments:
        log.debug("%s 入参 %s", title, text(arguments, ARGS_LIMIT))
    note_solidworks()
    began, done = time.perf_counter(), call
    try:
        result = run()
        seconds = time.perf_counter() - began
        failure = _failure(result)
        if failure is None:
            done = replace(call, seconds=seconds, ok=True)
            log.log(level, "%s 完成，用时 %.1f 秒", title, seconds)
            if log.isEnabledFor(logging.DEBUG) and not quiet:
                log.debug("%s 返回 %s", title, text(result, RESULT_LIMIT))
        else:
            brief = f"{failure.get('code', '')} {failure.get('message', '')}".strip()
            done = replace(call, seconds=seconds, ok=False, error=brief[:500])
            log.warning("%s 失败，用时 %.1f 秒：%s", title, seconds, text(failure, ERROR_LIMIT))
        return result
    except BaseException as exc:
        done = replace(call, seconds=time.perf_counter() - began, ok=False, error=f"{type(exc).__name__}: {exc}"[:500])
        log.warning("%s 异常，用时 %.1f 秒：%s", title, done.seconds, done.error, exc_info=True)
        raise
    finally:
        note_solidworks()
        with _lock:
            _running.pop(call.number, None)
            if not quiet:
                _recent.append(done)


def _with_images(answer: Any) -> Any:
    """结果里列了缩略图的，把图一并放进返回内容，客户端可以直接显示。"""
    texts = [c.text for c in getattr(answer, "content", ()) if c.type == "text"]
    if len(texts) != 1 or '"thumbnails"' not in texts[0] or answer.structured_content:
        return answer
    data = json.loads(texts[0])
    from mcp.types import ImageContent

    from .. import thumbnails
    for _, picture in thumbnails.images(data):
        answer.content.append(ImageContent(type="image", data=picture, mime_type="image/png"))
    return answer


def watch_rejected(server: Any) -> None:
    """没进到工具就被退回的调用（没有这个工具、参数格式不对）也要记：否则日志里看不出 AI 错在哪。
    正常返回的，附上缩略图。"""
    manager = server._tool_manager
    if getattr(manager.call_tool, "_cadmcp_logged", False):
        return
    original = manager.call_tool

    @functools.wraps(original)
    async def call_tool(name, arguments, *args, **kwargs):
        try:
            return _with_images(await original(name, arguments, *args, **kwargs))
        except Exception as exc:
            log.warning("%s 被退回，没有执行：%s", name, str(exc)[:ERROR_LIMIT])
            log.debug("%s 入参 %s", name, text(arguments, ARGS_LIMIT))
            with _lock:
                _recent.append(Call(next(_numbers), str(name), "", time.time(), ok=False, error=str(exc)[:500]))
            raise
    call_tool._cadmcp_logged = True
    manager.call_tool = call_tool


# ---------- SolidWorks 程序本身的开关 ----------
_solidworks: set[int] | None = None


def note_solidworks(pids: set[int] | None = None) -> None:
    """SolidWorks 启动、退出时各记一行，写明当时在执行哪一步；分得清是程序退出，还是只关了文件。"""
    global _solidworks
    if pids is None:
        if sys.platform != "win32":
            return
        from ..win_processes import process_images
        try:
            pids = {pid for pid, name in process_images().items() if name == "sldworks.exe"}
        except OSError:
            return
    with _lock:
        before, _solidworks = _solidworks, set(pids)
        doing = "、".join(f"#{c.number} {c.tool}" for c in _running.values()) or "没有 AI 调用"
    if before is None:
        log.info("SolidWorks %s", f"正在运行（进程 {'、'.join(map(str, sorted(pids)))}）" if pids else "没有运行")
        return
    for pid in sorted(pids - before):
        log.info("SolidWorks 已启动（进程 %s）；当时：%s", pid, doing)
    for pid in sorted(before - pids):
        log.warning("SolidWorks 已退出（进程 %s）；当时：%s", pid, doing)

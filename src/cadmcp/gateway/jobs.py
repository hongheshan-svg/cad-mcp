"""长任务（DESIGN §5.4）：大装配出图、建装配、干涉检查、导出等可能超过客户端工具超时（Codex 约 60 s）的调用，
传 background=true 时立即返回 job_id，AI 用 cad_job_status 轮询结果。

CAD 的 COM 接口是单线程的，CadService 也不是为并发设计的：任务在一个后台线程里按提交顺序逐个执行；
任务运行期间，其他会动 CAD/会话的工具调用直接返回 TARGET_BUSY（不排队等待，免得前台调用自己超时）。"""
from __future__ import annotations

import itertools
import json
import queue
import tempfile
import threading
import time
import traceback
import weakref
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from ..errors import NATIVE_ERROR, CadError


class JobCancelled(CadError):
    """Raised by a cooperative worker only after reaching a safe stop."""


class _Result:
    """Snapshot the MCP JSON payload outside the scheduler lock."""

    def __init__(self, result: dict[str, Any], limit: int):
        self._lock = threading.Lock()
        self._file = None
        self._data = zlib.compress(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode(), 1)
        if len(self._data) > limit:
            try:
                stream = tempfile.TemporaryFile(buffering=0)
                try:
                    if stream.write(self._data) != len(self._data):
                        raise OSError("incomplete job result write")
                except BaseException:
                    stream.close()
                    raise
            except OSError:
                # Even a full temp volume must not lose a completed CAD result.
                return
            self._file = stream
            # A concurrent status request can outlive eviction from history.
            weakref.finalize(self, stream.close)
            self._data = b""

    def read(self) -> dict[str, Any]:
        data = self._data
        if self._file is not None:
            with self._lock:
                self._file.seek(0)
                data = self._file.read()
        return json.loads(zlib.decompress(data))


@dataclass
class Job:
    id: str
    tool: str
    args: dict[str, Any]
    fn: Callable[[], dict[str, Any]] | None
    status: str = "queued"  # queued | running | done | failed | cancelled
    submitted: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    result: _Result | dict[str, Any] | None = None
    cancel_requested: bool = False

    def describe(self) -> dict[str, Any]:
        now = time.time()
        d: dict[str, Any] = {"job_id": self.id, "tool": self.tool, "args": self.args, "status": self.status,
                             "queued_s": round((self.started or self.finished or now) - self.submitted, 1),
                             "cancel_requested": self.cancel_requested,
                             "cancel_effective": self.status == "cancelled"}
        if self.started is not None:
            d["elapsed_s"] = round((self.finished or now) - self.started, 1)
        if self.cancel_requested:
            if self.status == "running":
                d["note"] = "已请求取消，等待任务确认停止。当前 CAD 调用可能仍会生效。"
            elif self.status == "cancelled":
                d["note"] = ("排队时已取消，未执行。" if self.started is None else
                             "任务已在安全边界停止，已完成的工作保留。请查看 result.error.details。")
            else:
                d["note"] = "取消未生效，请按实际任务结果核对工作区。"
        return d


class JobManager:
    def __init__(self, keep: int = 50, *, result_memory_bytes: int = 64 * 1024):
        self._result_memory_bytes = result_memory_bytes
        self._jobs: dict[str, Job] = {}
        self._queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._keep = keep
        self._finished: deque[str] = deque()
        self._worker: threading.Thread | None = None

    def submit(self, tool: str, args: dict[str, Any], fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            job = Job(f"j-{next(self._ids)}", tool, args, fn)
            self._jobs[job.id] = job
            self._queue.put(job.id)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="cadmcp-jobs", daemon=True)
                self._worker.start()
            return {"ok": True, **job.describe(), "hint": "用 cad_job_status(job_id) 查询进度与结果；其间其他 CAD 调用会返回 TARGET_BUSY"}

    def _finish(self, job: Job, status: str) -> None:
        # Caller holds the lock. A callback can capture the whole project and
        # service worker. History only needs the summary and published result.
        job.fn = None
        job.finished = time.time()
        job.status = status
        self._finished.append(job.id)
        if len(self._finished) > self._keep:
            del self._jobs[self._finished.popleft()]

    def _run(self) -> None:
        while True:
            try:
                job_id = self._queue.get(timeout=5)
            except queue.Empty:
                # An abandoned manager must not keep its entire history alive.
                with self._lock:
                    if self._queue.empty():
                        self._worker = None
                        return
                continue
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None or job.status == "cancelled":
                    continue
                job.status, job.started = "running", time.time()
            self._execute(job)
            del job

    def _execute(self, job: Job) -> None:
        try:
            assert job.fn is not None
            result = job.fn()
            status = "failed" if result.get("ok") is False else "done"
        except JobCancelled as e:
            # A late request cannot turn a completed operation or a native
            # failure into a cancellation, even if both report TARGET_BUSY.
            result, status = e.to_dict(), "cancelled"
        except CadError as e:
            result, status = e.to_dict(), "failed"
        except Exception as e:  # noqa: BLE001
            result = CadError(NATIVE_ERROR, f"{type(e).__name__}: {e}").to_dict() | {
                "trace": traceback.format_exc(limit=3)}
            status = "failed"
        try:
            snapshot = _Result(result, self._result_memory_bytes)
        except (TypeError, ValueError, RecursionError, OverflowError, MemoryError):
            # Some in-process adapters return non-JSON objects.
            snapshot = result
        with self._lock:
            job.result = snapshot
            self._finish(job, status)

    def running(self) -> Job | None:
        with self._lock:
            return next((j for j in self._jobs.values() if j.status in ("running", "queued")), None)

    def _lookup(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise CadError("DOC_NOT_FOUND", f"job {job_id!r} not found", hint=f"jobs: {sorted(self._jobs)}")
        return job

    def active(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            return job is not None and job.status in ("queued", "running")

    def status(self, job_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if job_id is None:
                return {"ok": True, "jobs": [j.describe() for j in self._jobs.values()]}
            job = self._lookup(job_id)
            response = {"ok": True, **job.describe()}
            snapshot = job.result
        if snapshot is not None:
            response["result"] = snapshot.read() if isinstance(snapshot, _Result) else snapshot
        return response

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._lookup(job_id)
            if job.status in ("queued", "running"):
                job.cancel_requested = True
            if job.status == "queued":
                self._finish(job, "cancelled")
            return {"ok": True, **job.describe()}

    def wait(self, job_id: str, timeout: float = 60.0) -> dict[str, Any]:
        """测试用：等任务结束。"""
        end = time.time() + timeout
        while time.time() < end:
            snapshot = self.status(job_id)
            if snapshot["status"] in ("done", "failed", "cancelled"):
                return snapshot
            time.sleep(0.02)
        raise TimeoutError(job_id)

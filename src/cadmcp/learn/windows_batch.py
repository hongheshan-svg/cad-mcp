"""Resume a dedicated SolidWorks learning worker from a confirmed readback pause."""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from threading import Timer
import time
from uuid import uuid4

import yaml

from ..adapters.solidworks.connection import DISCONNECTED_HRESULTS, disconnected_hresult
from ..adapters.solidworks.memory import available_memory_mb, cad_processes
from ..errors import TARGET_BUSY, TARGET_UNAVAILABLE, CadError

ATTEMPT_ENV = "CADMCP_LEARNING_BATCH_ATTEMPT"
PROCESSED_ENV = "CADMCP_LEARNING_BATCH_PROCESSED"
DEFERRED_ENV = "CADMCP_LEARNING_BATCH_DEFERRED"
TIMEOUT_ENV = "CADMCP_LEARNING_BATCH_FILE_TIMEOUT"
TIMEOUT_DEFERRED_ENV = "CADMCP_LEARNING_BATCH_TIMEOUT_DEFERRED"
TIMEOUT_PENDING_ENV = "CADMCP_LEARNING_BATCH_TIMEOUT_PENDING"
MEMORY_PAUSE_EXIT = 2
CONNECTION_PAUSE_EXIT = 4
FILE_TIMEOUT_EXIT = 5


def lost_solidworks_connection(adapter, error: BaseException) -> int | None:
    if disconnected_hresult(error) is None:
        return None
    # An individual model object can go stale while the application is healthy.
    try:
        adapter.sw.GetDocumentCount()
    except Exception as probe:
        return disconnected_hresult(probe)
    return None


def startup_headroom_mb(node_config: Path) -> int:
    """Use the same startup headroom as the single background worker in this node."""
    workers = yaml.safe_load(node_config.read_text(encoding="utf-8"))["workers"]
    if (not isinstance(workers, list) or len(workers) != 1 or not isinstance(workers[0], dict)
            or workers[0].get("adapter", workers[0].get("cad")) != "solidworks"):
        raise ValueError("Learning supervisor requires a node with a single SolidWorks worker")
    worker = workers[0]
    limit, reserve = worker.get("memory_hard_limit_mb", 0), worker.get("memory_reserve_mb", 4096)
    if worker.get("visible") is not False or type(limit) is not int or type(reserve) is not int or min(limit, reserve) <= 0:
        raise ValueError("Learning supervisor requires a capped SolidWorks background worker")
    return limit + reserve


def write_batch_progress(path: Path, state: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def arm_read_deadline(progress: Path, state: dict, file: str, seconds: float) -> Timer:
    """Arm inside a dedicated worker and cancel and join before appending the file record."""
    pause = {**deepcopy(state), "next_file": file, "paused_for_timeout": {"limit_seconds": seconds},
             "batch_finished": False, "finished": False}

    def expire() -> None:
        try:
            write_batch_progress(progress, pause)
        finally:
            # Windows closes the worker's private job handle, stopping the SolidWorks process it owns.
            os._exit(FILE_TIMEOUT_EXIT)

    timer = Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    return timer


def _current_progress(progress: Path, attempt: str) -> dict | None:
    try:
        state = json.loads(progress.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if (not isinstance(state, dict) or state.get("attempt_id") != attempt
            or type(state.get("processed")) is not int or state["processed"] < 0):
        return None
    return state


def _current_pause(progress: Path, attempt: str, exit_code: int) -> dict | None:
    state = _current_progress(progress, attempt)
    if state is None:
        return None
    if exit_code == FILE_TIMEOUT_EXIT:
        timeout = (state.get("paused_for_timeout") or {}).get("limit_seconds")
        if (type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
                and isinstance(state.get("next_file"), str) and state["next_file"]):
            return state
        return None
    if exit_code == CONNECTION_PAUSE_EXIT:
        connection = state.get("paused_for_connection") or {}
        code = connection.get("hresult")
        if (type(code) is int and (code & 0xFFFFFFFF) in DISCONNECTED_HRESULTS
                and isinstance(state.get("next_file"), str) and state["next_file"]):
            return state
        return None
    error = state.get("paused_for_memory") or {}
    details = error.get("details") or {}
    if details.get("resource") != "memory":
        return None
    if error.get("code") == TARGET_BUSY or (error.get("code") == TARGET_UNAVAILABLE and details.get("last_pressure")):
        return state
    return None


def _wait_until_ready(stop_file: Path, required_mb: int, interval: float, samples: int) -> bool:
    previous = None
    ready = 0
    while not stop_file.exists():
        memory = available_memory_mb()
        busy = cad_processes()
        reason = ("active CAD" if busy else "memory" if min(memory.values()) < required_mb else None)
        ready = 0 if reason else ready + 1
        if ready >= samples:
            return True
        if reason and reason != previous:
            print(f"Waiting for {reason}: required {required_mb} MiB, {memory}, CAD PIDs {sorted(busy)}", flush=True)
        previous = reason
        time.sleep(interval)
    return False


def supervise(command: list[str], progress: Path, stop_file: Path, required_mb: int, *, interval: float = 10.,
              deferred_files: tuple[str, ...] = (), deferred_timeout_files: tuple[str, ...] = (),
              pending_timeout_retries: tuple[str, ...] = (), file_timeout_seconds: float | None = None,
              retry_timeouts_after_queue: bool = False) -> int:
    """Run one worker at a time. Retry only a pause produced by the current worker."""
    samples = 1
    processed = 0
    retried = {(path, "timeout") for path in pending_timeout_retries}
    deferred = dict.fromkeys(deferred_files, "connection")
    deferred.update(dict.fromkeys(deferred_timeout_files, "timeout"))
    postponed = dict.fromkeys(path for path in pending_timeout_retries if path not in deferred)
    deferred.update(dict.fromkeys(postponed, "timeout"))
    while _wait_until_ready(stop_file, required_mb, interval, samples):
        if stop_file.exists():
            break
        attempt = uuid4().hex
        env = {**os.environ, ATTEMPT_ENV: attempt, PROCESSED_ENV: str(processed), DEFERRED_ENV: json.dumps(list(deferred))}
        env[TIMEOUT_DEFERRED_ENV] = json.dumps([path for path, reason in deferred.items() if reason == "timeout" and path not in postponed])
        env[TIMEOUT_PENDING_ENV] = json.dumps(list(postponed))
        if file_timeout_seconds is None:
            env.pop(TIMEOUT_ENV, None)
        else:
            env[TIMEOUT_ENV] = str(file_timeout_seconds)
        result = subprocess.run(command, env=env, check=False)
        if result.returncode == 0 and postponed and not stop_file.exists():
            completed = _current_progress(progress, attempt)
            if completed is not None and completed.get("queue_exhausted") is True:
                path = next(iter(postponed))
                del postponed[path]
                del deferred[path]
                processed += completed["processed"]
                samples = 2
                print(f"Retry {path} after the other queued files", flush=True)
                continue
        if result.returncode not in (MEMORY_PAUSE_EXIT, CONNECTION_PAUSE_EXIT, FILE_TIMEOUT_EXIT):
            return result.returncode
        pause = _current_pause(progress, attempt, result.returncode)
        if pause is None:
            return result.returncode
        if (result.returncode == FILE_TIMEOUT_EXIT
                and pause["paused_for_timeout"]["limit_seconds"] != file_timeout_seconds):
            return result.returncode
        if stop_file.exists():
            if result.returncode == FILE_TIMEOUT_EXIT and retry_timeouts_after_queue:
                path = pause["next_file"]
                key = "deferred_for_timeout" if (path, "timeout") in retried else "pending_timeout_retry"
                queue = pause.setdefault(key, [])
                if all(row["file"] != path for row in queue):
                    queue.append({"file": path})
                write_batch_progress(progress, pause)
            break
        processed += pause["processed"]
        if result.returncode in (CONNECTION_PAUSE_EXIT, FILE_TIMEOUT_EXIT):
            path = pause["next_file"]
            if path in deferred:
                return result.returncode
            reason = "timeout" if result.returncode == FILE_TIMEOUT_EXIT else "connection"
            failure = (path, reason)
            context = f"read exceeded {file_timeout_seconds:g} seconds" if reason == "timeout" else "SolidWorks disconnected"
            if failure in retried:
                deferred[path] = reason
                print(f"Deferred {path} after a second failure: {context}. Continue with other files", flush=True)
            else:
                retried.add(failure)
                if reason == "timeout" and retry_timeouts_after_queue:
                    postponed[path] = None
                    deferred[path] = reason
                    print(f"Postponed {path} until the other files have been read: {context}", flush=True)
                else:
                    print(f"Retry {path} from the saved checkpoint: {context}", flush=True)
        else:
            print(f"Worker paused for memory. Resume from {pause.get('next_file', 'the saved checkpoint')}", flush=True)
        samples = 2
    print("Stopped at the batch checkpoint", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node-config", type=Path, required=True)
    parser.add_argument("--progress", type=Path, required=True)
    parser.add_argument("--stop-file", type=Path, required=True)
    parser.add_argument("--interval", type=float, default=10.)
    parser.add_argument("--file-timeout-seconds", type=float, help="Optional per-file deadline for a dedicated readback worker")
    parser.add_argument("--defer-file", action="append", default=[],
                        help="Leave an identified, repeatedly disconnecting file pending during this run")
    parser.add_argument("--defer-timeout-file", action="append", default=[],
                        help="Leave an identified, repeatedly timed-out file pending during this run")
    parser.add_argument("--retry-timeout-file", action="append", default=[],
                        help="Carry over a file whose timeout retry is waiting for the end of the queue")
    parser.add_argument("--retry-timeouts-after-queue", action="store_true",
                        help="Retry a timed-out file after the worker confirms the other queued files are finished")
    parser.add_argument("worker", type=Path)
    parser.add_argument("worker_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if sys.platform != "win32" or not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("This supervisor requires Windows and a positive polling interval")
    if args.file_timeout_seconds is not None and (not math.isfinite(args.file_timeout_seconds) or args.file_timeout_seconds <= 0):
        parser.error("--file-timeout-seconds must be a finite positive number")
    if not args.worker.is_file():
        parser.error(f"Worker does not exist: {args.worker}")
    try:
        required_mb = startup_headroom_mb(args.node_config)
        command = [sys.executable, "-X", "utf8", str(args.worker.resolve()), *args.worker_args,
                   "--node-config", str(args.node_config.resolve()), "--stop-file", str(args.stop_file.resolve()),
                   "--progress-file", str(args.progress.resolve())]
        return supervise(command, args.progress, args.stop_file, required_mb, interval=args.interval,
                         deferred_files=tuple(args.defer_file), deferred_timeout_files=tuple(args.defer_timeout_file),
                         pending_timeout_retries=tuple(args.retry_timeout_file), file_timeout_seconds=args.file_timeout_seconds,
                         retry_timeouts_after_queue=args.retry_timeouts_after_queue)
    except (CadError, KeyError, OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

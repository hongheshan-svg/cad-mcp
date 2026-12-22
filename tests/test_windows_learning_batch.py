import json
import sys
from types import SimpleNamespace

import pytest

from cadmcp.errors import TARGET_BUSY, TARGET_UNAVAILABLE
from cadmcp.learn import windows_batch as batch


def test_learning_batch_retries_only_after_old_cad_exits_and_memory_recovers(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    stop = tmp_path / "stop.flag"
    samples = iter([(15000, {}), (15000, {42: "sldworks.exe"}), (14200, {}), (15100, {}), (15100, {})])
    checks, attempts = [], []

    def memory():
        checks.append(next(samples))
        return {"available_ram_mb": checks[-1][0], "available_commit_mb": 42000}

    def run(command, *, env, check):
        assert command == ["worker"] and not check
        attempts.append(env[batch.ATTEMPT_ENV])
        if len(attempts) == 1:
            progress.write_text(json.dumps({"attempt_id": attempts[0], "processed": 3, "next_file": "tube.SLDPRT",
                "paused_for_memory": {"code": TARGET_BUSY, "details": {"resource": "memory"}}}), encoding="utf-8")
            assert env[batch.PROCESSED_ENV] == "0"
            return SimpleNamespace(returncode=2)
        assert len(checks) == 5 and env[batch.PROCESSED_ENV] == "3"
        assert attempts[1] != attempts[0]
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(batch, "available_memory_mb", memory)
    monkeypatch.setattr(batch, "cad_processes", lambda: checks[-1][1])
    monkeypatch.setattr(batch, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=run))
    assert batch.supervise(["worker"], progress, stop, 14336) == 0
    assert len(attempts) == 2


@pytest.mark.parametrize("fault", ["different_attempt", "unexplained_crash", "missing_outcome"])
def test_learning_batch_does_not_replay_stale_pause_or_unexplained_failure(tmp_path, monkeypatch, fault):
    progress = tmp_path / "progress.json"
    attempts = []

    def run(_, *, env, check):
        attempts.append(env[batch.ATTEMPT_ENV])
        if fault != "missing_outcome":
            progress.write_text(json.dumps({
                "attempt_id": "old" if fault == "different_attempt" else attempts[-1], "processed": 0,
                "paused_for_memory": {"code": TARGET_UNAVAILABLE, "details": {
                    "resource": "memory", "last_pressure": {"available_ram_mb": 3800} if fault == "different_attempt" else None}},
            }), encoding="utf-8")
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(batch, "_wait_until_ready", lambda *_: True)
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=run))
    assert batch.supervise(["worker"], progress, tmp_path / "stop.flag", 14336) == 2
    assert len(attempts) == 1


@pytest.mark.parametrize("session_lost", [True, False])
def test_disconnect_requires_a_failed_application_probe(session_lost):
    class Disconnected(Exception):
        hresult = -2147417848

    def count():
        if session_lost:
            raise Disconnected()
        return 0

    app = SimpleNamespace(sw=SimpleNamespace(GetDocumentCount=count))
    error = RuntimeError("native read failed")
    error.__cause__ = Disconnected()
    assert batch.lost_solidworks_connection(app, error) == (Disconnected.hresult if session_lost else None)


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_learning_batch_retries_confirmed_connection_failure_once(tmp_path, monkeypatch, retry_succeeds):
    progress = tmp_path / "progress.json"
    readiness, attempts = [], []

    def ready(_, __, ___, samples):
        readiness.append(samples)
        return True

    def run(_, *, env, check):
        attempts.append(env[batch.ATTEMPT_ENV])
        if len(attempts) > 1 and retry_succeeds:
            assert env[batch.PROCESSED_ENV] == "7"
            assert json.loads(env[batch.DEFERRED_ENV]) == []
            return SimpleNamespace(returncode=0)
        if len(attempts) == 3:
            assert env[batch.PROCESSED_ENV] == "7"
            assert json.loads(env[batch.DEFERRED_ENV]) == ["fixture.SLDASM"]
            return SimpleNamespace(returncode=0)
        progress.write_text(json.dumps({"attempt_id": attempts[-1],
            "processed": 7 if len(attempts) == 1 else 0, "next_file": "fixture.SLDASM",
            "paused_for_connection": {"hresult": -2147417848}}), encoding="utf-8")
        return SimpleNamespace(returncode=batch.CONNECTION_PAUSE_EXIT)

    monkeypatch.setattr(batch, "_wait_until_ready", ready)
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=run))
    assert batch.supervise(["worker"], progress, tmp_path / "stop.flag", 10240) == 0
    assert len(set(attempts)) == (2 if retry_succeeds else 3)
    assert readiness == ([1, 2] if retry_succeeds else [1, 2, 2])


def test_learning_batch_recovers_twice_timed_out_file_without_writing_a_record(tmp_path, monkeypatch):
    worker = tmp_path / "worker.py"
    worker.write_text('''
import json
import os
from pathlib import Path
import sys
import time

from cadmcp.learn import windows_batch as batch

progress, records = map(Path, sys.argv[1:])
prior = int(os.environ[batch.PROCESSED_ENV])
timeout = float(os.environ[batch.TIMEOUT_ENV])
deferred = json.loads(os.environ[batch.TIMEOUT_DEFERRED_ENV])
attempt = os.environ[batch.ATTEMPT_ENV]
if deferred:
    assert prior == 1 and deferred == ["slow.SLDASM"]
    assert json.loads(os.environ[batch.DEFERRED_ENV]) == deferred
    timer = batch.arm_read_deadline(progress, {"attempt_id": attempt, "processed": 0}, "next.SLDPRT", timeout)
    timer.cancel()
    timer.join()
    with records.open("a", encoding="utf-8") as stream:
        stream.write("next.SLDPRT\\n")
    batch.write_batch_progress(progress, {"attempt_id": attempt, "processed": 1, "finished": False})
else:
    if not prior:
        records.write_text("first.SLDPRT\\n", encoding="utf-8")
    batch.arm_read_deadline(progress, {"attempt_id": attempt, "processed": int(prior == 0)}, "slow.SLDASM", timeout)
    time.sleep(5)
    raise AssertionError("the blocked worker should have exited")
''', encoding="utf-8")
    progress, records = tmp_path / "progress.json", tmp_path / "records.txt"
    readiness = []

    def ready(_, __, ___, samples):
        readiness.append(samples)
        return True

    monkeypatch.setattr(batch, "_wait_until_ready", ready)
    command = [sys.executable, str(worker), str(progress), str(records)]
    assert batch.supervise(command, progress, tmp_path / "stop.flag", 10240, file_timeout_seconds=.25) == 0
    assert readiness == [1, 2, 2]
    assert records.read_text(encoding="utf-8").splitlines() == ["first.SLDPRT", "next.SLDPRT"]


def test_timeout_retry_waits_for_remaining_files_and_keeps_confirmed_deferral(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    runs = []
    validated = []
    slow = "slow.SLDASM"
    prior = "earlier.SLDASM"

    def run(_, *, env, **kwargs):
        index = len(runs)
        runs.append((json.loads(env[batch.DEFERRED_ENV]), json.loads(env[batch.TIMEOUT_PENDING_ENV]),
                     json.loads(env[batch.TIMEOUT_DEFERRED_ENV]), int(env[batch.PROCESSED_ENV])))
        state = {"attempt_id": env[batch.ATTEMPT_ENV], "processed": 0}
        if index in (0, 2):
            state.update(next_file=slow, paused_for_timeout={"limit_seconds": 1.})
            exit_code = batch.FILE_TIMEOUT_EXIT
        else:
            if index == 1:
                validated.extend(["next.SLDPRT", "other.SLDASM"])
                state["processed"] = len(validated)
            state["queue_exhausted"] = True
            exit_code = 0
        batch.write_batch_progress(progress, state)
        return SimpleNamespace(returncode=exit_code)

    monkeypatch.setattr(batch, "_wait_until_ready", lambda *_: True)
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=run))
    assert batch.supervise(["worker"], progress, tmp_path / "stop.flag", 10240, deferred_timeout_files=(prior,),
                           file_timeout_seconds=1., retry_timeouts_after_queue=True) == 0
    assert runs == [([prior], [], [prior], 0), ([prior, slow], [slow], [prior], 0),
                    ([prior], [], [prior], 2), ([prior, slow], [], [prior, slow], 2)]
    assert validated == ["next.SLDPRT", "other.SLDASM"]


@pytest.mark.parametrize("queue_exhausted", [True, False])
def test_resumes_postponed_timeout_only_after_current_worker_exhausts_queue(tmp_path, monkeypatch, queue_exhausted):
    progress = tmp_path / "progress.json"
    slow = "slow.SLDASM"
    observed = []

    def run(_, *, env, **kwargs):
        deferred = json.loads(env[batch.TIMEOUT_PENDING_ENV])
        observed.append((deferred, int(env[batch.PROCESSED_ENV])))
        batch.write_batch_progress(progress, {"attempt_id": env[batch.ATTEMPT_ENV], "processed": 1,
                                              "queue_exhausted": queue_exhausted})
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(batch, "_wait_until_ready", lambda *_: True)
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=run))
    assert batch.supervise(["worker"], progress, tmp_path / "stop.flag", 10240,
                           pending_timeout_retries=(slow,), file_timeout_seconds=1.) == 0
    assert observed == ([([slow], 0), ([], 1)] if queue_exhausted else [([slow], 0)])


def test_boundary_stop_records_timeout_retry_for_next_supervisor(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    stop = tmp_path / "stop.flag"

    def run(_, *, env, **kwargs):
        batch.write_batch_progress(progress, {"attempt_id": env[batch.ATTEMPT_ENV], "processed": 1,
                                              "next_file": "slow.SLDASM", "paused_for_timeout": {"limit_seconds": 1.}})
        stop.touch()
        return SimpleNamespace(returncode=batch.FILE_TIMEOUT_EXIT)

    monkeypatch.setattr(batch, "_wait_until_ready", lambda *_: True)
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=run))
    assert batch.supervise(["worker"], progress, stop, 10240, file_timeout_seconds=1., retry_timeouts_after_queue=True) == 0
    receipt = json.loads(progress.read_text(encoding="utf-8"))
    assert receipt["processed"] == 1 and receipt["pending_timeout_retry"] == [{"file": "slow.SLDASM"}]


def test_stop_request_while_waiting_does_not_start_a_cad_worker(tmp_path, monkeypatch):
    stop = tmp_path / "stop.flag"
    monkeypatch.setattr(batch, "available_memory_mb", lambda: {"available_ram_mb": 14000, "available_commit_mb": 42000})
    monkeypatch.setattr(batch, "cad_processes", lambda: {})
    monkeypatch.setattr(batch, "time", SimpleNamespace(sleep=lambda _: stop.touch()))
    monkeypatch.setattr(batch, "subprocess", SimpleNamespace(run=lambda *_, **__: pytest.fail("CAD worker started")))
    assert batch.supervise(["worker"], tmp_path / "progress.json", stop, 14336) == 0


def test_learning_supervisor_uses_configured_cap_and_reserve(tmp_path):
    config = tmp_path / "worker.yaml"
    config.write_text("workers:\n- adapter: solidworks\n  visible: false\n  memory_hard_limit_mb: 10240\n", encoding="utf-8")
    assert batch.startup_headroom_mb(config) == 14336

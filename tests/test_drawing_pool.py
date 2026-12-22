import json
import threading
from contextlib import nullcontext
from copy import copy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from project_queue_stress import project_drawings
from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.adapters.solidworks import memory as sw_memory
from cadmcp.errors import CadError
from cadmcp.gateway import drawing_pool, server
from cadmcp.gateway.drawing_pool import DrawingJob


@pytest.fixture(autouse=True)
def stable_host_memory(monkeypatch):
    # Fake CAD jobs must not depend on how much commit a running desktop CAD session uses.
    # Pressure tests override this baseline with their own samples.
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))


def _project():
    pairs, assembly, drawing = project_drawings()
    return [DrawingJob(part=p, drawing=d) for p, d in pairs], assembly, drawing


def test_process_preflight_matches_threads_and_preserves_cad_error(svc, monkeypatch):
    svc.change_begin("ProcessCheck")
    jobs, _, _ = _project()
    monkeypatch.setattr(drawing_pool.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=6144, available_commit_mb=5632))
    pool = drawing_pool.ProjectDrawings({"process_planning": True})
    count, plans = pool.plan(svc, jobs, 10, svc.current)
    assert count == 2
    assert plans == svc.drawing_pool.plan(svc, jobs, 10, svc.current)[1]
    jobs[0].part.base.thickness = -1
    with pytest.raises(CadError) as local:
        drawing_pool._prepare(jobs[0], 10)
    with pytest.raises(CadError) as remote:
        pool.plan(svc, jobs, 10, svc.current)
    assert remote.value.to_dict() == local.value.to_dict()
    assert not svc._models()


def test_shared_project_one_writer_four_distinct_parts(svc, monkeypatch):
    svc.change_begin("OneProject")
    jobs, assembly, drawing = _project()
    main = threading.get_ident()
    calls, prepared = [], []
    build, prepare = svc.build, drawing_pool._prepare

    def plan(*args):
        prepared.append(threading.get_ident())
        return prepare(*args)

    def write(spec):
        assert len(prepared) == 4
        calls.append((spec.name, threading.get_ident()))
        return build(spec)

    monkeypatch.setattr(drawing_pool, "_prepare", plan)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=6144, available_commit_mb=5632))
    monkeypatch.setattr(svc, "build", write)
    monkeypatch.setattr(svc, "interference", lambda name: dict(ok=True, count=0, method="exact", interferences=[]))
    session = svc._session()
    result = svc.drawing_pool.run(svc, jobs, assembly, drawing)
    assert result["ok"] and result["change_id"] == session.id
    assert result["planning_workers"] == 2 and all(t != main for t in prepared)
    assert len(calls) == 10 and all(t == main for _, t in calls)
    assert [item["kind"] for item in result["created"]] == ["part"] * 4 + ["assembly"] + ["drawing"] * 5
    assert all(Path(item["file"]).parent == session.work for item in result["created"])
    assert result["review"]["drawings"] == 5
    assert svc.drawing_pool.status()["running"] is None
    assert svc.drawing_pool.status()["cad_writers"] == 1


def test_ingest_once_and_preserve_existing(svc):
    svc.change_begin("Reuse")
    jobs, _, _ = _project()
    with pytest.raises(CadError, match="one job"):
        svc.drawing_pool.run(svc, [jobs[0], jobs[0]])
    assert not svc._models()
    old = Path(svc.build(jobs[0].part)["file"])
    before = old.read_bytes()
    with pytest.raises(CadError, match="one job"):
        svc.drawing_pool.run(svc, jobs)
    assert old.read_bytes() == before


def test_project_rejects_incomplete_references_before_build(svc):
    svc.change_begin("Invalid")
    jobs, assembly, drawing = _project()
    with pytest.raises(ValueError, match="own part"):
        DrawingJob(part=jobs[0].part, drawing=jobs[1].drawing)
    with pytest.raises(CadError, match="unknown part"):
        svc.drawing_pool.run(svc, jobs[:-1], assembly, drawing)
    with pytest.raises(CadError, match="both assembly"):
        svc.drawing_pool.run(svc, jobs, assembly)
    assert not svc._models()


def test_low_memory_stops_before_writes(svc, monkeypatch):
    svc.change_begin("Low")
    jobs, _, _ = _project()
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=4096, available_commit_mb=20000))
    with pytest.raises(CadError, match="insufficient"):
        svc.drawing_pool.run(svc, jobs)
    assert not svc._models()
    assert "cad_drawing_capacity" in server._JOB_FREE


@pytest.mark.parametrize("fault", ["native", "sidecar", "spec", "deps", "regen", "rules", "basis", "journal"])
def test_resume_rechecks_reused_part_before_next_write(svc, monkeypatch, fault):
    svc.change_begin("ExistingSource")
    jobs, assembly, drawing = _project()
    extra = jobs.pop()
    svc.build(extra.part)
    model = svc._models()[extra.part.name]
    pool = svc.drawing_pool
    with pytest.raises(CadError, match="stopped"):
        pool.run(svc, jobs, assembly, drawing, cancelled=lambda: len(svc._models()) == 2)
    journal, = svc._session().root.glob("project-*.json")
    saved = json.loads(journal.read_text(encoding="utf8"))
    assert [r["name"] for r in saved["reused"]] == [model.name]
    assert len(saved["completed"]) == 1
    if fault == "native":
        model.file.write_bytes(b"revision outside CAD")
    elif fault == "sidecar":
        model.file.with_name(model.name + ".spec.json").write_text("{}", encoding="utf8")
    elif fault == "spec":
        model.spec = model.spec.model_copy(update={"title": "different"})
    elif fault == "deps":
        model.deps.add("missing")
    elif fault == "regen":
        model.regen["status"] = "errors"
    elif fault == "rules":
        model.findings.append({"severity": "error", "rule": "test"})
    elif fault == "basis":
        model.spec_basis_sha256 = "0" * 64
    else:
        saved["reused"] = []
        journal.write_text(json.dumps(saved), encoding="utf8")
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(svc, "build", build)
    with pytest.raises(CadError, match="saved model changed|dependencies changed"):
        pool.run(svc, jobs, assembly, drawing, resume=True)
    build.assert_not_called()


def test_resume_completed_spec_sidecar_changed(svc):
    svc.change_begin("Sidecar")
    jobs = _project()[0][:1]
    with pytest.raises(CadError, match="stopped"):
        svc.drawing_pool.run(svc, jobs, cancelled=lambda: bool(svc._models()))
    model, = svc._models().values()
    model.file.with_name(model.name + ".spec.json").write_text("{}", encoding="utf8")
    with pytest.raises(CadError, match="saved model changed"):
        svc.drawing_pool.run(svc, jobs, resume=True)


def test_resume_changed_workspace_file(svc):
    svc.change_begin("WorkspaceSource")
    jobs, assembly, drawing = _project()
    extra = jobs.pop()
    part = svc._session().work / "outside.sldprt"
    part.write_bytes(b"original")
    for component in assembly.components:
        if component.source == "part:" + extra.part.name:
            component.source = "file:" + part.name
    with pytest.raises(CadError, match="stopped"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing, cancelled=lambda: bool(svc._models()))
    part.write_bytes(b"new")
    with pytest.raises(CadError, match="workspace assembly input changed"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing, resume=True)
    assert len(svc._models()) == 1


def test_workspace_bom_edits_bound_to_relative_path_and_digest(svc):
    svc.change_begin("WorkspaceBom")
    session = svc._session()
    _, assembly, _ = _project()
    for i, folder in enumerate(("left", "right")):
        path = session.work / folder / "item.sldprt"
        path.parent.mkdir()
        path.write_bytes(b"old")
        assembly.components[i].source = f"file:{folder}/item.sldprt"
    progress = drawing_pool.ProjectProgress(session, [assembly], [assembly.name], False, {})
    path.write_bytes(b"new")
    edit = dict(file="right/item.sldprt", before_sha256=sha256(b"old").hexdigest(),
                after_sha256=sha256(b"new").hexdigest())
    progress.apply_bom_edits(dict(workspace_bom_properties=[edit]))
    progress.save("low_memory")
    drawing_pool.ProjectProgress(session, [assembly], [assembly.name], True, {})
    with pytest.raises(CadError, match="unexpected BOM"):
        progress.apply_bom_edits(dict(workspace_bom_properties=[edit]))
    (session.work / "left/item.sldprt").write_bytes(b"new")
    with pytest.raises(CadError, match="workspace assembly input changed"):
        progress.verify_completed()


def test_unchanged_reused_part_resumes_with_bom_edit(svc, monkeypatch):
    svc.change_begin("RetainExisting")
    jobs, assembly, drawing = _project()
    extra = jobs.pop()
    svc.build(extra.part)
    svc.build(extra.drawing)
    original = svc.build
    part = svc._models()[extra.part.name].file

    def with_bom(spec):
        result = original(spec)
        if spec is drawing:
            before = sha256(part.read_bytes()).hexdigest()
            part.write_bytes(part.read_bytes() + b" ")
            result["workspace_bom_properties"] = [dict(file=part.name, before_sha256=before,
                                                        after_sha256=sha256(part.read_bytes()).hexdigest())]
        return result

    monkeypatch.setattr(svc, "build", with_bom)
    monkeypatch.setattr(svc, "interference", lambda name: dict(ok=True, method="exact", count=0))
    with pytest.raises(CadError, match="stopped"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing, cancelled=lambda: len(svc._models()) == 7)
    result = svc.drawing_pool.run(svc, jobs, assembly, drawing, resume=True)
    assert result["resumed"] == 5 and len(result["created"]) == 8
    assert result["review"]["drawings"] == 5


def test_cancellation_between_parts_keeps_completed_work(svc):
    svc.change_begin("Stop")
    jobs, _, _ = _project()
    with pytest.raises(CadError, match="stopped"):
        svc.drawing_pool.run(svc, jobs, cancelled=lambda: bool(svc._models()))
    assert list(svc._models()) == [jobs[0].part.name]
    assert svc.drawing_pool.status()["running"] is None
    progress, = svc._session().root.glob("project-*.json")
    saved = json.loads(progress.read_text(encoding="utf8"))
    assert saved["stage"] == "cancelled" and len(saved["remaining"]) == 7
    first = Path(saved["completed"][0]["file"])
    modified = first.stat().st_mtime_ns
    result = svc.drawing_pool.run(svc, jobs, resume=True)
    assert result["resumed"] == 1 and len(result["created"]) == 8
    assert first.stat().st_mtime_ns == modified
    assert json.loads(progress.read_text(encoding="utf8"))["remaining"] == []
    with pytest.raises(CadError, match="complete"):
        svc.drawing_pool.run(svc, jobs, resume=True)


def _mock_verified_drawings(svc, monkeypatch):
    def review(**kwargs):
        report = svc._session().root / "test-review.json"
        models = svc._models()
        rows = []
        for m in models.values():
            if m.kind != "drawing":
                continue
            pdf = report.parent / f"{len(rows)+1:03}.pdf"
            pdf.write_bytes(m.name.encode())
            inputs = {str(p): sha256(p.read_bytes()).hexdigest() for p in (m.file, models[m.spec.model].file)}
            rows.append(dict(name=m.name, file=str(m.file),
                             native=dict(status="verified", name=m.name, file=str(m.file), native_sha256=inputs),
                             pdf=dict(status="verified", file=pdf.name, drawing_file=str(m.file),
                                      native_sha256=inputs, sha256=sha256(pdf.read_bytes()).hexdigest())))
        report.write_text(json.dumps(dict(drawings=rows)), encoding="utf8")
        return dict(evidence=str(report), evidence_sha256=sha256(report.read_bytes()).hexdigest())

    monkeypatch.setattr(svc, "prepare_review", review)


@pytest.mark.parametrize("fault", [
    "pdf", "missing", "manifest", "duplicate", "wrong_owner", "wrong_file", "redirect", "stale_export", "external"
])
def test_final_review_checks_print_and_native_identity(svc, monkeypatch, fault):
    svc.change_begin("ReviewFiles")
    monkeypatch.setattr(svc._target().adapter, "single_project", lambda: nullcontext(42), raising=False)
    _mock_verified_drawings(svc, monkeypatch)
    prepare = svc.prepare_review

    def change(**kwargs):
        review = prepare(**kwargs)
        manifest = Path(review["evidence"])
        pdf = manifest.parent / "001.pdf"
        if fault == "pdf":
            pdf.write_bytes(b"replacement")
        elif fault == "missing":
            pdf.unlink()
        elif fault == "manifest":
            manifest.write_bytes(manifest.read_bytes() + b" ")
        else:
            data = json.loads(manifest.read_bytes())
            row = data["drawings"][0]
            if fault == "duplicate":
                data["drawings"].append(row)
            elif fault == "wrong_owner":
                del row["native"]["native_sha256"][next(k for k in row["native"]["native_sha256"] if k != row["file"])]
            elif fault == "wrong_file":
                row["native"]["file"] = "other"
            elif fault == "redirect":
                row["pdf"]["file"] = "../001.pdf"
            elif fault == "stale_export":
                row["pdf"]["native_sha256"][row["file"]] = "0" * 64
            elif fault == "external":
                row["pdf"]["external_native_sha256"] = {"supplier": "1" * 64}
            manifest.write_text(json.dumps(data), encoding="utf8")
            review["evidence_sha256"] = sha256(manifest.read_bytes()).hexdigest()
        return review

    monkeypatch.setattr(svc, "prepare_review", change)
    jobs = _project()[0][:1]
    with pytest.raises(CadError, match="unverified drawings"):
        svc.drawing_pool.run(svc, jobs)
    journal, = svc._session().root.glob("project-*.json")
    assert json.loads(journal.read_bytes())["stage"] != "complete"
    monkeypatch.setattr(svc, "prepare_review", prepare)
    assert svc.drawing_pool.run(svc, jobs, resume=True)["resumed"] == 2


@pytest.mark.parametrize("outcome", ["recover", "cancel", "timeout", "immediate", "changed", "spec", "hard_limit"])
def test_pinned_writer_waits_without_repeating_saved_parts(svc, monkeypatch, outcome):
    svc.change_begin("Pinned")
    jobs = _project()[0][:2]
    adapter = svc._target(svc._session().target_id).adapter
    pins = Mock(return_value=nullcontext(345))
    sampler = Mock()
    sampler.boundary.side_effect = lambda: (1000, 1000) if not svc._models() else (2500, 2500)
    monkeypatch.setattr(adapter, "single_project", pins, raising=False)
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)
    if outcome == "hard_limit":
        monkeypatch.setattr(adapter, "memory_hard_limit_mb", 4500, raising=False)
    clock = [0.]
    monkeypatch.setattr(drawing_pool, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    pool = drawing_pool.ProjectDrawings({"memory_wait_s": 0 if outcome == "immediate" else 2})

    def free():
        low = svc._models() and (clock[0] == 0 or outcome == "timeout")
        return dict(available_ram_mb=15000, available_commit_mb=5000 if low else 15000)

    def wait(pid, seconds):
        assert pid == 345 and 0 < seconds <= 1.
        journal = Path(pool.snapshot["progress"])
        data = json.loads(journal.read_text(encoding="utf8"))
        assert data["stage"] == "waiting_memory"
        part, = data["completed"]
        assert part["name"] == jobs[0].part.name
        if outcome == "changed":
            Path(part["file"]).write_bytes(b"external change")
        if outcome == "spec":
            model = svc._models()[part["name"]]
            model.spec = model.spec.model_copy(update={"title": "changed while waiting"})
        clock[0] += seconds

    _mock_verified_drawings(svc, monkeypatch)
    monkeypatch.setattr(adapter, "wait_project_memory", wait, raising=False)
    monkeypatch.setattr(drawing_pool, "_available", free)
    if outcome == "recover":
        result = pool.run(svc, jobs)
        assert result["memory"]["recoveries"] == 1 and len(result["created"]) == 4
        assert {r["pid"] for r in result["created"]} == {345}
    else:
        with pytest.raises(CadError) as exc:
            pool.run(svc, jobs, cancelled=lambda: outcome == "cancel" and clock[0] > 0)
        message = {"cancel": "stopped at project boundary", "changed": "saved model changed",
                   "spec": "saved model changed"}
        assert message.get(outcome, "memory reserve") in str(exc.value)
        assert len(svc._models()) == 1
    if outcome == "hard_limit":
        paused_step = pool.status(adapter, change_id=svc.current)["paused_step"]
        assert paused_step["process_shortfall_at_pause_mb"] == 49
    pins.assert_called_once()
    assert clock[0] == {"timeout": 2., "immediate": 0., "hard_limit": 0.}.get(outcome, 1.)


def test_memory_pressure_persists_progress_and_rechecks_hash(svc, monkeypatch):
    svc.change_begin("Pressure")
    jobs, _, _ = _project()
    monkeypatch.setattr(drawing_pool, "_available", lambda: {"available_ram_mb": 4096 if svc._models() else 8192})
    with pytest.raises(CadError, match="memory reserve"):
        svc.drawing_pool.run(svc, jobs)
    progress, = svc._session().root.glob("project-*.json")
    saved = json.loads(progress.read_text(encoding="utf8"))
    assert saved["stage"] == "low_memory" and len(saved["completed"]) == 1
    path = Path(saved["completed"][0]["file"])
    path.write_bytes(b"edited after save")
    with pytest.raises(CadError, match="saved model changed"):
        svc.drawing_pool.run(svc, jobs, resume=True)
    assert path.read_bytes() == b"edited after save"


def _interrupt_close(svc, monkeypatch, jobs, *, assembly=None, drawing=None, fail_at=1):
    adapter = svc._target(svc._session().target_id).adapter
    unload = Mock(wraps=adapter.unload_generated)
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(adapter, "unload_generated", unload)
    monkeypatch.setattr(svc, "build", build)
    unload.side_effect = [None] * (fail_at - 1) + [RuntimeError("interrupted close")]
    with pytest.raises(RuntimeError, match="interrupted close"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing)
    unload.side_effect = None
    journal, = svc._session().root.glob("project-*.json")
    data = json.loads(journal.read_text(encoding="utf8"))
    assert data["stage"] == "pending_verification" and len(data["completed"]) == fail_at - 1
    assert data["pending"]["name"] == data["remaining"][0]
    return build, unload, journal, data


@pytest.mark.parametrize("fail_at", [1, 2])
def test_resume_retries_only_close_and_checks_then_reviews(svc, monkeypatch, fail_at):
    svc.change_begin("Interrupted")
    jobs = _project()[0][:1]
    build, unload, journal, data = _interrupt_close(svc, monkeypatch, jobs, fail_at=fail_at)
    path = Path(data["pending"]["file"])
    modified = path.stat().st_mtime_ns
    unload.side_effect = RuntimeError("still open")
    with pytest.raises(RuntimeError, match="still open"):
        svc.drawing_pool.run(svc, jobs, resume=True)
    assert build.call_count == fail_at
    unload.side_effect = None
    checked = Mock(wraps=svc._check_rebuild)
    monkeypatch.setattr(svc, "_check_rebuild", checked)
    result = svc.drawing_pool.run(svc, jobs, resume=True)
    assert checked.call_args_list[0].args[0]["name"] == data["pending"]["name"]
    assert unload.call_args_list[fail_at + 1].args == ([path],)
    assert result["resumed"] == fail_at and result["review"]["drawings"] == 1
    assert build.call_count == 2 and path.stat().st_mtime_ns == modified
    saved = json.loads(journal.read_text(encoding="utf8"))
    assert saved["stage"] == "complete" and "pending" not in saved
    assert not svc.drawing_pool._pending


@pytest.mark.parametrize("fault", ["replaced", "edited", "tamper", "spec", "pid", "lost_receipt",
                                   "regen", "rules", "during_close"])
def test_resume_rejects_invalid_pending_model(svc, monkeypatch, fault):
    svc.change_begin("Untrusted")
    jobs = _project()[0][:1]
    build, unload, journal, data = _interrupt_close(svc, monkeypatch, jobs)
    model = svc._models()[jobs[0].part.name]
    if fault == "replaced":
        svc._models()[model.name] = copy(model)
    elif fault == "edited":
        model.file.write_bytes(b"external edit")
    elif fault == "tamper":
        data["pending"]["file"] = str(svc._session().root / "unrelated")
        journal.write_text(json.dumps(data), encoding="utf8")
    elif fault == "spec":
        model.spec = model.spec.model_copy(update={"title": "different"})
    elif fault == "pid":
        adapter = svc._target(svc._session().target_id).adapter
        monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(71), raising=False)
    elif fault == "lost_receipt":
        svc.drawing_pool = drawing_pool.ProjectDrawings()
    elif fault == "regen":
        model.regen["status"] = "errors"
    elif fault == "rules":
        model.findings.append({"severity": "error", "message": "failed on inspection"})
    elif fault == "during_close":
        unload.side_effect = lambda paths: paths[0].write_bytes(b"changed while unloading")
    with pytest.raises(CadError, match="pending|host|engineering checks"):
        svc.drawing_pool.run(svc, jobs, resume=True)
    assert build.call_count == 1 and list(svc._models()) == [model.name]
    assert not json.loads(journal.read_text(encoding="utf8"))["completed"]
    if fault != "during_close":
        assert unload.call_count == 1


def test_interrupted_assembly_sheet_verifies_bom_edits_and_reruns_interference(svc, monkeypatch):
    svc.change_begin("InterruptedBom")
    jobs, assembly, drawing = _project()
    original = svc.build
    interference = Mock(return_value=dict(ok=True, count=0, method="exact", interferences=[]))
    monkeypatch.setattr(svc, "interference", interference)

    def build_with_bom(spec):
        result = original(spec)
        if spec is drawing:
            part = svc._models()[jobs[0].part.name].file
            before = sha256(part.read_bytes()).hexdigest()
            part.write_bytes(part.read_bytes() + b" ")
            result["workspace_bom_properties"] = [dict(
                file=part.name, before_sha256=before, after_sha256=sha256(part.read_bytes()).hexdigest())]
        return result

    monkeypatch.setattr(svc, "build", build_with_bom)
    build, _, _, data = _interrupt_close(svc, monkeypatch, jobs, assembly=assembly, drawing=drawing, fail_at=6)
    assert data["pending"]["kind"] == "drawing"
    first = data["completed"][0]
    assert first["sha256"] == sha256(Path(first["file"]).read_bytes()).hexdigest()
    interference.return_value = dict(ok=True, count=1, method="exact", interferences=[{}])
    with pytest.raises(CadError, match="interference review"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing, resume=True)
    assert build.call_count == 6
    interference.return_value = dict(ok=True, count=0, method="exact", interferences=[])
    result = svc.drawing_pool.run(svc, jobs, assembly, drawing, resume=True)
    assert result["resumed"] == 6 and result["review"]["drawings"] == 5
    assert build.call_count == 10


def test_interrupted_close_cannot_hide_a_failed_build_result(svc, monkeypatch):
    svc.change_begin("BadBuild")
    jobs = _project()[0][:1]
    original = svc.build

    def failed(spec):
        result = original(spec)
        result["rules"] = dict(passed=False, findings=[])
        return result

    monkeypatch.setattr(svc, "build", failed)
    build, _, _, _ = _interrupt_close(svc, monkeypatch, jobs)
    with pytest.raises(CadError, match="pending model"):
        svc.drawing_pool.run(svc, jobs, resume=True)
    assert build.call_count == 1


def test_resume_on_memory_sample_error_after_save(svc, monkeypatch):
    svc.change_begin("Sampling")
    jobs = _project()[0][:1]
    # Reach the injected post-save sampler failure even when a real CAD job
    # is consuming the host's memory. Reserve pauses have separate tests.
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=15000, available_commit_mb=15000))
    sampler = Mock()
    sampler.boundary.side_effect = [(1000, 1000), (1000, 1000), RuntimeError("sample failed")]
    adapter = svc._target(svc._session().target_id).adapter
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(svc, "build", build)
    with pytest.raises(RuntimeError, match="sample failed"):
        svc.drawing_pool.run(svc, jobs)
    sampler.boundary.side_effect = None
    sampler.boundary.return_value = (1000, 1000)
    result = svc.drawing_pool.run(svc, jobs, resume=True)
    assert result["resumed"] == 1 and result["review"]["drawings"] == 1
    assert build.call_count == 2


def test_recheck_interrupted_after_close_does_not_bypass_final_review(svc, monkeypatch):
    svc.change_begin("Recheck")
    jobs = _project()[0][:1]
    adapter = svc._target(svc._session().target_id).adapter
    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(312), raising=False)
    check = Mock(side_effect=[None, MemoryError("interrupted check")])
    monkeypatch.setattr(svc, "_check_rebuild", check)
    build = Mock(wraps=svc.build)
    monkeypatch.setattr(svc, "build", build)
    with pytest.raises(MemoryError, match="interrupted check"):
        svc.drawing_pool.run(svc, jobs)
    check.side_effect = None
    evidence = svc._session().root / "unverified.json"
    evidence.write_text('{"drawings": []}', encoding="utf8")
    monkeypatch.setattr(svc, "prepare_review", lambda **kwargs: dict(evidence=str(evidence), evidence_sha256=sha256(evidence.read_bytes()).hexdigest()))
    with pytest.raises(CadError, match="unverified drawings"):
        svc.drawing_pool.run(svc, jobs, resume=True)
    assert build.call_count == 2 and check.call_count == 3
    journal, = svc._session().root.glob("project-*.json")
    assert json.loads(journal.read_text(encoding="utf8"))["stage"] != "complete"


def test_project_monitor_distinguishes_an_old_peak_and_closes_on_error(monkeypatch):
    samples = iter([(600, 10000), (1800, 10000), (750, 10000), (810, 10200), (850, 10200)])
    process = SimpleNamespace(peak=0, close=Mock())

    def sample():
        current, process.peak = next(samples)
        return current

    process.sample = sample
    monkeypatch.setattr(sw_memory, "ProcessMemory", lambda pid: process)
    monkeypatch.setattr(sw_memory.ProjectMemory, "_watch", lambda self: self._stop.wait())
    with pytest.raises(RuntimeError, match="pause"):
        with sw_memory.ProjectMemory(123) as monitor:
            assert monitor.current_mb() == 1800
            assert monitor.boundary() == (750, 1800)
            assert monitor.boundary() == (810, 10200)
            assert monitor.boundary() == (850, 850)
            raise RuntimeError("pause")
    process.close.assert_called_once()
    assert not monitor._thread.is_alive()


def test_project_sampler_catches_short_open_peak_and_defers_failure_until_save(monkeypatch):
    process = SimpleNamespace(peak=0, close=Mock(), sample=Mock(side_effect=[1000, 1499, 1100, OSError("read")]))
    monkeypatch.setattr(sw_memory, "ProcessMemory", lambda pid: process)
    monkeypatch.setattr(sw_memory.ProjectMemory, "_watch", lambda self: self._stop.wait())
    adapter = object.__new__(SolidWorksAdapter)
    adapter._project_pid = 123
    with adapter.project_memory(123) as monitor:
        adapter._observe_project_memory()
        assert monitor.boundary() == (1100, 1499)
        adapter._observe_project_memory()
        adapter._observe_project_memory()
        with pytest.raises(CadError, match="memory monitoring failed"):
            monitor.boundary()
    assert adapter._project_sampler is None
    assert process.sample.call_count == 4
    process.close.assert_called_once()


@pytest.mark.parametrize("resource", ["available_ram_mb", "available_commit_mb"])
def test_native_peak_pauses_before_next_write_and_survives_resume(svc, monkeypatch, resource):
    svc.change_begin("Growth")
    jobs = _project()[0][:2]
    sampler = Mock()
    # Checkpoint, first part, then a transient 2,400 MiB increment.
    sampler.boundary.side_effect = [(500, 500), (500, 500), (700, 2900)]
    adapter = svc._target(svc._session().target_id).adapter
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)
    free = dict(available_ram_mb=15000, available_commit_mb=15000)
    free[resource] = 8000
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    with pytest.raises(CadError, match="memory reserve") as error:
        svc.drawing_pool.run(svc, jobs)
    assert error.value.details["required_available_mb"] == 8120
    progress = Path(error.value.details["progress"])
    saved = json.loads(progress.read_text(encoding="utf8"))
    assert saved["memory"]["max_growth_mb"] == {"document": 2400}
    assert saved["memory"]["paused_before"]["stage"] == jobs[1].part.name
    assert len(saved["completed"]) == 1
    first = Path(saved["completed"][0]["file"])
    modified = first.stat().st_mtime_ns
    sampler.boundary.side_effect = None
    sampler.boundary.return_value = (700, 700)
    with pytest.raises(CadError, match="memory reserve"):
        svc.drawing_pool.run(svc, jobs, resume=True)
    free[resource] = 8120
    result = svc.drawing_pool.run(svc, jobs, resume=True)
    assert result["resumed"] == 1 and len(result["created"]) == 4
    assert first.stat().st_mtime_ns == modified
    assert result["memory"]["max_growth_mb"]["document"] == 2400


def test_assembly_and_review_use_larger_budget_even_for_small_parts(svc, monkeypatch):
    svc.change_begin("AssemblyMemory")
    jobs, assembly, drawing = _project()
    adapter = svc._target(svc._session().target_id).adapter
    sampler = Mock()
    sampler.boundary.return_value = (600, 600)
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)
    monkeypatch.setattr(svc, "interference", lambda name: dict(ok=True, count=0, method="exact", interferences=[]))
    free = dict(available_ram_mb=8500, available_commit_mb=16000)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    with pytest.raises(CadError, match="memory reserve") as error:
        svc.drawing_pool.run(svc, jobs, assembly, drawing)
    assert error.value.details["step_mb"] == 4096
    assert error.value.details["stage"] == assembly.name
    assert len(svc._models()) == 4
    free["available_ram_mb"] = 14000
    original = svc.prepare_review

    def review(**kwargs):
        free["available_ram_mb"] = 8500
        return original(**kwargs)

    monkeypatch.setattr(svc, "prepare_review", review)
    with pytest.raises(CadError, match="memory reserve") as error:
        svc.drawing_pool.run(svc, jobs, assembly, drawing, resume=True)
    assert error.value.details["category"] == "assembly"
    assert error.value.details["stage"].startswith("review/")
    assert len(svc._models()) == 10


def test_planning_and_status_honor_stricter_adapter_reserve(svc, monkeypatch):
    svc.change_begin("PlannerReserve")
    server.init(svc)
    monkeypatch.setattr(svc._target().adapter, "memory_reserve_mb", 7000, raising=False)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=15000, available_commit_mb=7255))
    info = server.cad_drawing_capacity()
    assert info["planning_capacity"] == 0 and info["effective_reserve_mb"] == 7000
    with pytest.raises(CadError, match="insufficient planning memory"):
        svc.drawing_pool.run(svc, _project()[0])
    assert not svc._models()


def test_final_check_rejects_change_while_reviewing(svc, monkeypatch):
    svc.change_begin("ReviewChange")
    jobs = _project()[0][:1]
    review = svc.prepare_review

    def mutate(**kwargs):
        report = review(**kwargs)
        svc._models()[jobs[0].part.name].file.write_bytes(b"replaced")
        return report

    monkeypatch.setattr(svc, "prepare_review", mutate)
    with pytest.raises(CadError, match="saved model changed"):
        svc.drawing_pool.run(svc, jobs)
    journal, = svc._session().root.glob("project-*.json")
    assert json.loads(journal.read_text(encoding="utf8"))["stage"] != "complete"


def test_native_step_must_also_fit_the_process_limit(monkeypatch):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=15000, available_commit_mb=14000))
    monitor = Mock()
    monitor.boundary.return_value = (3100, 3100)
    adapter = SimpleNamespace(memory_hard_limit_mb=5000, memory_reserve_mb=6000)
    budget = drawing_pool._ProjectHeadroom(drawing_pool.ProjectConfig(), adapter, monitor, SimpleNamespace(data={}))
    blocked, info = budget.check("document")
    assert blocked and info["hard_limit_mb"] == 5000 and info["required_available_mb"] == 8048
    assert info["process_shortfall_mb"] == 149 and info["system_memory_sufficient"]


def test_paused_step_uses_current_memory_and_observed_peak(monkeypatch):
    pool = drawing_pool.ProjectDrawings(dict(native_step_mb=900))
    adapter = SimpleNamespace(memory_reserve_mb=6000)
    free = dict(available_ram_mb=15000, available_commit_mb=7499)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    pool.remember_pause(dict(change_id="one", stage="low_memory", memory=dict(
        max_growth_mb=dict(document=1200), paused_before=dict(stage="Post", pid=42, category="document"))))
    info = pool.status(adapter, change_id="one")
    step = info["paused_step"]
    assert info["planning_capacity"] > 0 and not step["system_memory_sufficient"]
    assert step["required_available_mb"] == 7500 and step["shortfall_mb"]["available_commit_mb"] == 1
    free.update(available_ram_mb=7400, available_commit_mb=8000)
    assert pool.status(adapter, change_id="one")["paused_step"]["shortfall_mb"]["available_ram_mb"] == 100
    free.clear()
    assert pool.status(adapter, change_id="one")["paused_step"]["system_memory_sufficient"] is None
    pool.remember_pause(dict(stage="cancelled"))
    assert pool.status(adapter, change_id="one")["paused_step"] is None


def test_memory_trace_separates_retained_commit_from_transient_peaks(monkeypatch):
    free = dict(available_ram_mb=15000, available_commit_mb=9000)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    monitor, wait, release, active = Mock(), Mock(), Mock(), Mock()
    adapter = SimpleNamespace(wait_project_memory=wait, release_project_references=release)
    monitor.boundary.side_effect = [(5156, 5156), (5450, 5652), (5501, 5703), (5501, 5501), (5427, 5501)]
    progress = SimpleNamespace(data={})
    budget = drawing_pool._ProjectHeadroom(drawing_pool.ProjectConfig(), adapter, monitor, progress)
    assert not budget.check("document", "part")[0]
    assert not budget.check("document", "review_document")[0]
    budget.measure()
    free["available_commit_mb"] = 6800
    wait.side_effect = lambda *_: free.update(available_commit_mb=7400)
    budget.settle(adapter, 345, active)
    release.assert_called_once_with(345)
    wait.assert_called_once_with(345, 1.)
    active.assert_called_once()
    history = progress.data["memory"]
    assert history["phases"]["part"] == dict(steps=1, net_change_mb=294, max_increment_mb=496)
    assert history["phases"]["review_document"]["net_change_mb"] == 51
    assert history["net_change_mb"] == 271
    assert history["final_cleanup"] == dict(before_mb=5501, after_mb=5427, waited_s=1, net_change_mb=-74)


@pytest.mark.parametrize("budget_s,available,expected", [(0, 5000, 0), (30, 5000, 5), (2, 5000, 2), (30, 12000, 0)])
def test_final_cleanup_is_bounded_and_never_claims_a_release(monkeypatch, budget_s, available, expected):
    monitor, wait, release = Mock(), Mock(), Mock()
    adapter = SimpleNamespace(wait_project_memory=wait, release_project_references=release)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=available))
    config = drawing_pool.ProjectConfig(memory_wait_s=budget_s)
    budget = drawing_pool._ProjectHeadroom(config, adapter, monitor, SimpleNamespace(data={}))
    monitor.boundary.return_value = (500, 500)
    budget.measure()
    monitor.boundary.return_value = (1300, 1600)
    budget.measure()
    budget.settle(adapter, 123, Mock())
    assert wait.call_count == expected and budget.history["final_cleanup"]["net_change_mb"] == 0
    assert budget.history["net_change_mb"] == 800


def test_release_rechecks_saved_files_even_when_pressure_clears_without_sleep(svc, monkeypatch):
    svc.change_begin("DropRefs")
    adapter = svc._target().adapter
    sampler, wait = Mock(), Mock()
    sampler.boundary.return_value = (600, 610)
    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(345), raising=False)
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)
    monkeypatch.setattr(adapter, "wait_project_memory", wait, raising=False)
    recovered = []
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(
        available_commit_mb=5000 if svc._models() and not recovered else 15000))

    def release(pid):
        recovered.append(pid)
        model, = svc._models().values()
        model.file.write_bytes(b"changed during release")

    monkeypatch.setattr(adapter, "release_project_references", release, raising=False)
    with pytest.raises(CadError, match="saved model changed"):
        svc.drawing_pool.run(svc, _project()[0][:2])
    assert recovered == [345]
    wait.assert_not_called()


def test_interference_stops_before_drawings(svc, monkeypatch):
    svc.change_begin("Clash")
    jobs, assembly, drawing = _project()
    monkeypatch.setattr(svc, "interference", lambda name: dict(ok=True, count=1, method="exact"))
    with pytest.raises(CadError, match="interference"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing)
    assert all(m.kind != "drawing" for m in svc._models().values())


def test_writer_pinned_no_recycle_or_reconnect():
    app = Mock()
    app.GetProcessID.return_value = 7
    adapter = SimpleNamespace(sw=SimpleNamespace(_app=app), _restart=Mock())
    with SolidWorksAdapter.single_project(adapter) as pid:
        assert pid == 7
        SolidWorksAdapter._recycle_if_needed(adapter)
        app.GetProcessID.return_value = 8
        with pytest.raises(CadError, match="host changed"):
            SolidWorksAdapter._recycle_if_needed(adapter)
        app.GetProcessID.return_value = 7
    adapter._restart.assert_not_called()
    assert adapter._project_pid is None


def _calibration_history():
    return dict(fingerprint="a"*64, target="SW", pid=345, remaining=[],
                completed=[dict(kind="part", pid=345), dict(kind="drawing", pid=345)],
                memory=dict(phases=dict(drawing=dict(steps=1, max_increment_mb=357),
                                        review_document=dict(steps=1, max_increment_mb=397))))


def test_drawing_calibration_only_for_repeated_part_sheets(monkeypatch):
    journal = _calibration_history()
    sample = drawing_pool.DrawingCalibration.from_journal(journal)
    config = drawing_pool.ProjectConfig(native_step_mb=900, drawing_calibration=sample)
    journal["memory"] = dict(max_growth_mb=dict(document=715))
    sampler = Mock(boundary=lambda: (6900, 6900))
    budget = drawing_pool._ProjectHeadroom(config, SimpleNamespace(), sampler, SimpleNamespace(data=journal))
    assert budget.estimate("document", "drawing") == budget.estimate("document", "review_document") == 596
    assert budget.estimate("document", "part") == budget.estimate("document") == 900
    assert budget.estimate("assembly", "drawing") == 4096
    for key, other in (("pid", 4), ("fingerprint", "b"*64), ("target", "other")):
        saved = journal[key]
        journal[key] = other
        assert budget.estimate("document", "drawing") == 900
        journal[key] = saved
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=15000, available_commit_mb=5715))
    blocked, info = budget.check("document", "drawing")
    assert blocked and info["reserve_mb"] == 5120 and info["required_available_mb"] == 5716
    journal["memory"]["phases"] = {"drawing": dict(max_increment_mb=800)}
    assert budget.estimate("document", "review_document") == 1200
    journal.update(change_id="change", stage="low_memory")
    journal["memory"]["paused_before"] = dict(info, stage="Sheet", pid=345)
    pool = drawing_pool.ProjectDrawings(config)
    pool.remember_pause(journal)
    assert pool.status(change_id="change")["paused_step"]["step_mb"] == 1200


@pytest.mark.parametrize("fault", ["remaining", "assembly", "other_pid", "review", "drawing", "missing", "empty"])
def test_drawing_calibration_rejects_missing_evidence(fault):
    journal = _calibration_history()
    if fault == "missing":
        del journal["memory"]["phases"]["drawing"]
    elif fault == "empty":
        journal["completed"].pop()
        journal["memory"]["phases"]["drawing"]["steps"] = 0
    elif fault == "remaining":
        journal["remaining"] = ["Other"]
    elif fault == "assembly":
        journal["completed"][0]["kind"] = "assembly"
    elif fault == "other_pid":
        journal["completed"][1]["pid"] = 123
    elif fault == "review":
        journal["memory"]["phases"]["review_document"]["steps"] = 0
    else:
        journal["memory"]["phases"]["drawing"]["steps"] = 2
    with pytest.raises(ValueError):
        drawing_pool.DrawingCalibration.from_journal(journal)


def test_single_build_protects_saved_models_before_unloading(svc, monkeypatch):
    svc.change_begin("SingleGuard")
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "guard_native_builds", True, raising=False)
    jobs, assembly, drawing = _project()
    for job in jobs:
        svc.build(job.part)
    svc.build(assembly)
    model = svc._models()[jobs[0].part.name]
    digest = sha256(model.file.read_bytes()).digest()
    unload = Mock()
    monkeypatch.setattr(adapter, "unload_generated", unload)
    available = dict(available_ram_mb=14000, available_commit_mb=5302)
    monkeypatch.setattr(drawing_pool, "_available", lambda: available.copy())
    forecast = svc.drawing_pool.status(adapter)["standalone_steps"]
    assert forecast["document"]["shortfall_mb"]["available_commit_mb"] == 1866
    assert forecast["assembly"]["required_available_mb"] == 9216
    for spec, kind in [(jobs[0].part, "assembly"), (jobs[0].drawing, "document"),
                       (assembly, "assembly"), (drawing, "assembly")]:
        with pytest.raises(CadError) as exc:
            svc.build(spec)
        assert exc.value.code == "TARGET_BUSY"
        assert exc.value.details["operation"] == "build"
        assert exc.value.details["category"] == kind
        assert exc.value.details["shortfall_mb"] == forecast[kind]["shortfall_mb"]
    available["available_commit_mb"] = 8200
    with pytest.raises(CadError) as exc:
        svc.build(jobs[0].part)
    assert exc.value.details["category"] == "assembly"
    assert exc.value.details["shortfall_mb"]["available_commit_mb"] == 1016
    unload.assert_not_called()
    assert sha256(model.file.read_bytes()).digest() == digest
    assert not any(m.needs_rebuild for m in svc._models().values())


def test_single_pinned_build_reclaims_and_resamples(svc, monkeypatch):
    svc.change_begin("PinnedBuild")
    adapter = svc._target().adapter
    free = dict(available_ram_mb=14000, available_commit_mb=5302)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    release = Mock()
    wait = Mock(side_effect=lambda pid, seconds: free.update(available_commit_mb=7168))
    for key, value in dict(guard_native_builds=True, _project_pid=42, release_project_references=release,
                           wait_project_memory=wait).items():
        monkeypatch.setattr(adapter, key, value, raising=False)
    result = svc.build(_project()[0][0].part)
    assert result["ok"]
    release.assert_called_once_with(42)
    wait.assert_called_once_with(42, 1.)


def test_single_guard_stops_at_deadline_or_process_limit(monkeypatch):
    adapter = SimpleNamespace(_project_pid=42, release_project_references=Mock(),
                              wait_project_memory=Mock(), memory_hard_limit_mb=0)
    pool = drawing_pool.ProjectDrawings({"memory_wait_s": 1})
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_commit_mb=5500))
    ticks = iter([10., 10., 11.])
    monkeypatch.setattr(drawing_pool, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(CadError) as exc:
        pool.require_document_headroom(adapter)
    assert exc.value.details["shortfall_mb"]["available_commit_mb"] == 1668
    adapter.release_project_references.assert_called_once_with(42)
    adapter.wait_project_memory.assert_called_once_with(42, 1.)
    adapter.memory_hard_limit_mb = 5000
    adapter.memory_status = lambda: dict(committed_mb=2952, hard_limit_mb=5000)
    with pytest.raises(CadError) as exc:
        pool.require_document_headroom(adapter)
    assert exc.value.details["process_shortfall_mb"] == 1
    adapter.release_project_references.assert_called_once_with(42)


def test_two_thousand_standalone_admissions_with_changing_pressure(monkeypatch):
    """Exercise the real guard against scripted samples without allocating CAD memory."""
    pool = drawing_pool.ProjectDrawings()
    session = SimpleNamespace(id="Pressure")
    adapter = SimpleNamespace(guard_native_builds=True, memory_reserve_mb=5120)
    free = {}
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    held = recovered = 0
    for i in range(2000):
        assembly = i % 5 == 0
        limit = 9216 if assembly else 7168
        free.update(available_ram_mb=limit + 100, available_commit_mb=limit)
        key = "available_ram_mb" if i % 2 else "available_commit_mb"
        if i % 3 == 0:
            free[key] = limit - 1
            with pytest.raises(CadError) as exc:
                pool.require_build_headroom(adapter, session, str(i), assembly=assembly)
            assert exc.value.details["shortfall_mb"][key] == 1
            held += 1
            free[key] = limit
        pool.require_build_headroom(adapter, session, str(i), assembly=assembly)
        recovered += int(i % 3 == 0)
    assert held == recovered == 667
    assert not pool._pending and pool.snapshot is None


def test_queue_admission_expires_after_failed_write(svc, monkeypatch):
    svc.change_begin("QueueAdmission")
    adapter = svc._target().adapter
    sampler = Mock()
    sampler.boundary.return_value = (500, 500)
    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(71), raising=False)
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)
    monkeypatch.setattr(adapter, "guard_native_builds", True, raising=False)
    jobs = _project()[0][:1]
    with monkeypatch.context() as patch:
        guard = Mock(side_effect=AssertionError("queue budget was applied twice"))
        patch.setattr(svc.drawing_pool, "require_document_headroom", guard)
        patch.setattr(adapter, "build_part", Mock(side_effect=RuntimeError("write failed")))
        with pytest.raises(RuntimeError, match="write failed"):
            svc.drawing_pool.run(svc, jobs)
        guard.assert_not_called()
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_commit_mb=5302))
    with pytest.raises(CadError, match="insufficient memory for native build"):
        svc.build(jobs[0].part)


@pytest.mark.parametrize("recovered", [True, False])
def test_planner_reclaims_before_readmitting_completed_batch(svc, monkeypatch, recovered):
    svc.change_begin("Resize")
    jobs, _, _ = _project()
    pool = drawing_pool.ProjectDrawings({"process_planning": True})
    events = []
    free = dict(available_ram_mb=9000, available_commit_mb=5632)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    monkeypatch.setattr(drawing_pool.os, "cpu_count", lambda: 8)

    class Worker:
        def __init__(self, max_workers, mp_context):
            assert mp_context.get_start_method() == "spawn"
            assert max_workers == 2
            self.size = 0

        def __enter__(self):
            events.append(("start", 0))
            return self

        def map(self, func, batch, frames, checks):
            self.size = max(self.size, len(batch))
            events.append(("batch", len(batch)))
            for job, frame, check in zip(batch, frames, checks, strict=True):
                yield func(job, frame, check)
            if self.size == 2:
                free["available_commit_mb"] = 5200

        def __exit__(self, *_):
            events.append(("exit", self.size))
            if recovered:
                free["available_commit_mb"] = 5632

    monkeypatch.setattr(drawing_pool, "ProcessPoolExecutor", Worker)
    if recovered:
        metrics = {}
        count, plans = pool.plan(svc, jobs, 25, svc.current, metrics=metrics)
        assert count == 2 and [p["name"] for p in plans] == [j.part.name for j in jobs]
        assert events == [("start", 0), ("batch", 2), ("exit", 2), ("start", 0),
                          ("batch", 1), ("batch", 1), ("exit", 1)]
        assert metrics["recycled_pools"] == 1 and metrics["smallest_pool"] == 1
        assert metrics["last_reclaim"]["available_delta_mb"]["available_commit_mb"] == 432
    else:
        with pytest.raises(CadError) as exc:
            pool.run(svc, jobs)
        assert exc.value.code == "TARGET_BUSY"
        assert exc.value.details["planned"] == 2
        assert exc.value.details["shortfall_mb"]["available_commit_mb"] == 176
        assert events == [("start", 0), ("batch", 2), ("exit", 2)]
        assert pool.snapshot is None
    assert not svc._models()


def test_process_planner_retires_on_smaller_nonzero_budget(svc, monkeypatch):
    import multiprocessing

    svc.change_begin("Reduce")
    jobs, _, _ = _project()
    expected = svc.drawing_pool.plan(svc, jobs, 25, svc.current)[1]
    pool = drawing_pool.ProjectDrawings({"process_planning": True})
    monkeypatch.setattr(drawing_pool.os, "cpu_count", lambda: 8)
    samples = iter((5632, 5376))
    prior = set(multiprocessing.active_children())
    monkeypatch.setattr(drawing_pool, "_available",
                        lambda: dict(available_ram_mb=9000, available_commit_mb=next(samples, 5632)))
    metrics = {}
    count, actual = pool.plan(svc, jobs, 25, svc.current, metrics=metrics)
    assert not set(multiprocessing.active_children()) - prior
    assert count == 2 and actual == expected
    assert metrics["recycled_pools"] == 1 and metrics["last_reclaim"]["before_capacity"] == 1
    assert metrics["last_reclaim"]["after_capacity"] == 2 and metrics["batches"] == 3
    assert metrics["restored_batches"] == 0


def test_capacity_recovers_only_after_sustained_headroom(svc, monkeypatch):
    svc.change_begin("RecoverPlanning")
    jobs, _, _ = _project()
    pool = drawing_pool.ProjectDrawings()
    monkeypatch.setattr(drawing_pool.os, "cpu_count", lambda: 8)
    samples = iter([5632, 5200, 5632] + [5632]*7 + [5376])
    monkeypatch.setattr(drawing_pool, "_available",
                        lambda: dict(available_ram_mb=9000, available_commit_mb=next(samples, 5632)))
    observed = []
    prepare = drawing_pool._prepare

    def capture(*args):
        observed.append(pool.snapshot["workers"])
        return prepare(*args)

    monkeypatch.setattr(drawing_pool, "_prepare", capture)
    metrics = {}
    _, plans = pool.plan(svc, jobs*6, 25, svc.current, metrics=metrics)
    assert len(plans) == 24 and metrics["recycled_pools"] == metrics["restored_batches"] == 1
    assert observed == [2]*2 + [1]*16 + [2]*6


@pytest.mark.parametrize("outcome", ["recover", "changed", "pressure"])
def test_saved_cleanup_rechecks_files_and_admission(svc, monkeypatch, outcome):
    svc.change_begin("SavedCleanup")
    _mock_verified_drawings(svc, monkeypatch)
    adapter = svc._target(svc._session().target_id).adapter
    pool = drawing_pool.ProjectDrawings({"memory_wait_s": 0})
    jobs = _project()[0][:2]
    calls = []
    main = threading.get_ident()

    def sample():
        amount = 1300 if svc._models() and not calls else 1000
        return amount, amount

    def release(pid):
        assert pid == 345 and threading.get_ident() == main
        calls.append(len(svc._models()))
        if len(calls) == 1:
            progress = json.loads(Path(pool.snapshot["progress"]).read_text(encoding="utf8"))
            assert progress["stage"] == "saved" and len(progress["completed"]) == 1
            if outcome == "changed":
                Path(progress["completed"][0]["file"]).write_bytes(b"changed during cleanup")

    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(345), raising=False)
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(SimpleNamespace(boundary=sample)), raising=False)
    monkeypatch.setattr(adapter, "release_project_references", release, raising=False)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(
        available_ram_mb=16000, available_commit_mb=5000 if calls and outcome == "pressure" else 16000))
    if outcome != "recover":
        with pytest.raises(CadError, match="saved model changed" if outcome == "changed" else "memory reserve"):
            pool.run(svc, jobs)
        assert calls == [1] and len(svc._models()) == 1
        return
    result = pool.run(svc, jobs)
    assert calls[0] == 1 and result["ok"]
    memory = result["memory"]
    assert memory["phases"]["part"]["steps"] == 2
    assert memory["phases"]["part"]["net_change_mb"] == 300
    assert memory["saved_cleanup"] == dict(attempts=1, net_change_mb=-300,
        last=dict(completed=1, before_mb=1300, after_mb=1000, threshold_mb=256, interval=1))


def test_retained_cache_backs_off_without_hiding_pressure(monkeypatch):
    free = dict(available_ram_mb=16000, available_commit_mb=530000)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    adapter = SimpleNamespace(release_project_references=Mock())
    current = 1000
    monitor = SimpleNamespace(boundary=lambda: (current, current))
    budget = drawing_pool._ProjectHeadroom(drawing_pool.ProjectConfig(), adapter, monitor, SimpleNamespace(data={}))
    budget.check("document")
    attempts = []
    for count in range(1, 2001):
        current += 256
        free["available_commit_mb"] -= 256
        assert not budget.check("document")[0]
        if budget.cleanup_saved(adapter, 42, count):
            attempts.append(count)
            assert not budget.check("document")[0]
    assert attempts[:7] == [1, 3, 7, 15, 31, 63, 127]
    assert attempts[-1] == 1983 and len(attempts) == 36
    assert budget.history["saved_cleanup"]["net_change_mb"] == 0
    assert budget.history["phases"]["document"]["steps"] == 2000
    free["available_commit_mb"] = 7167
    assert budget.check("document")[0]


def test_client_growth_triggers_cleanup_when_sw_is_flat_and_tracks_other_commit(monkeypatch):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    client = dict(client_pid=123, client_mb=100, client_com_interfaces=3,
                  system_commit_mb=5100, commit_limit_mb=30000)
    sw = 1000

    def release(pid):
        assert pid == 42
        client.update(client_mb=105, client_com_interfaces=4, system_commit_mb=6005)

    adapter = SimpleNamespace(project_client_memory=lambda: client, release_project_references=Mock(side_effect=release))
    monitor = SimpleNamespace(boundary=lambda: (sw, sw))
    progress = SimpleNamespace(data={})
    budget = drawing_pool._ProjectHeadroom(drawing_pool.ProjectConfig(), adapter, monitor, progress)
    budget.check("document")
    client["system_commit_mb"] += 900
    budget.check("document")
    assert not budget.cleanup_saved(adapter, 42, 1)
    client.update(client_mb=400, client_com_interfaces=75, system_commit_mb=6300)
    budget.check("document")
    assert budget.cleanup_saved(adapter, 42, 2)
    adapter.release_project_references.assert_called_once_with(42)
    stats = budget.history["commit_samples"]
    assert stats["last_release"]["trigger"] == ["client"]
    assert "sw_cleanup" not in stats
    assert budget.history["phases"]["document"]["client_net_change_mb"] == 300
    assert stats["initial"]["other_commit_mb"] == 4000
    assert stats["latest"]["other_commit_mb"] == 4900
    assert stats["last_release"]["before"]["client_mb"] == 400
    assert stats["last_release"]["after"]["client_mb"] == 105
    assert stats["peaks"]["client_com_interfaces"] == 75
    assert stats["latest"]["client_com_interfaces"] == 4
    assert budget.history["saved_cleanup"]["net_change_mb"] == 0
    sw += 300
    budget.check("document")
    assert budget.cleanup_saved(adapter, 42, 3)
    assert stats["releases"] == 2
    assert stats["sw_cleanup"] == dict(attempts=1, net_change_mb=0)
    client.update(client_pid=321, client_mb=10)
    resumed = drawing_pool._ProjectHeadroom(drawing_pool.ProjectConfig(), adapter, monitor, progress)
    resumed.measure()
    assert resumed.history["commit_samples"]["initial"]["client_pid"] == 321
    assert resumed.history["commit_samples"]["peaks"]["client_mb"] == 10
    assert "sw_cleanup" not in resumed.history["commit_samples"]
    assert resumed.history["host_samples"] == dict(initial={"solidworks_mb": 1000}, peaks={"solidworks_mb": 1300},
                                                    latest={"solidworks_mb": 1300}, runs=2)


@pytest.mark.parametrize("remaining,hard", [(7168, False), (7167, False), (7168, True)])
def test_standalone_pressure_rechecks_all_limits_once(monkeypatch, remaining, hard):
    samples = iter([7000, remaining])
    monkeypatch.setattr(drawing_pool, "_available",
                        lambda: dict(available_commit_mb=next(samples), available_ram_mb=10000))
    tracker = SimpleNamespace(reclaim=Mock(return_value={"client_change_mb": -180}))
    adapter = SimpleNamespace(standalone_memory=tracker, memory_hard_limit_mb=5000 if hard else 0,
                              memory_status=Mock(side_effect=[dict(committed_mb=2000, hard_limit_mb=5000),
                                                              dict(committed_mb=2952, hard_limit_mb=5000)]))
    pool = drawing_pool.ProjectDrawings()
    if remaining == 7168 and not hard:
        pool.require_document_headroom(adapter)
    else:
        with pytest.raises(CadError) as error:
            pool.require_document_headroom(adapter)
        details = error.value.details
        assert details["client_cleanup"]["client_change_mb"] == -180
        assert (details["process_shortfall_mb"] if hard else details["shortfall_mb"]["available_commit_mb"]) == 1
    tracker.reclaim.assert_called_once_with()


def test_standalone_scope_reclaims_once_after_nested_unload_and_skips_pinned(monkeypatch):
    from contextlib import ExitStack

    adapter = object.__new__(SolidWorksAdapter)
    tracker = adapter.standalone_memory = sw_memory.StandaloneMemory()
    adapter._open_documents = lambda: {}
    events = []
    adapter._unload_release_documents = lambda paths: events.append("unload")
    amount = 100
    monkeypatch.setattr(sw_memory, "client_memory_snapshot", lambda: dict(client_mb=amount))

    def reclaim():
        nonlocal amount
        events.append("gc")
        amount = 101
        return 9

    monkeypatch.setattr("gc.collect", reclaim)
    with pytest.raises(ValueError), ExitStack() as stack:
        stack.enter_context(adapter._close_opened_documents())
        stack.enter_context(adapter._close_opened_documents())
        amount = 356
        raise ValueError("interrupted")
    assert events == ["unload", "unload", "gc"]
    summary = drawing_pool.ProjectDrawings().status(adapter)["standalone_client_memory"]
    assert summary["boundaries"] == 1 and summary["attempts"] == 1
    assert summary["last_cleanup"]["client_change_mb"] == -255
    adapter._project_pid = 42
    with adapter._close_opened_documents():
        amount = 900
    assert tracker.summary == summary and events[-1] == "unload"


def test_standalone_retained_growth_backs_off_without_disabling_pressure(monkeypatch):
    amount = 100
    monkeypatch.setattr(sw_memory, "client_memory_snapshot", lambda: dict(client_mb=amount))
    monkeypatch.setattr("gc.collect", lambda: 0)
    tracker = sw_memory.StandaloneMemory()
    tracker.observe()
    for _ in range(2000):
        amount += 256
        tracker.unloaded(256)
    assert tracker.summary["attempts"] == 36
    assert tracker.summary["last_cleanup"]["client_change_mb"] == 0
    assert tracker.reclaim()["reason"] == "pressure"
    assert tracker.summary["attempts"] == 37


def test_standalone_unload_history_is_bounded_and_does_not_mix_hosts(monkeypatch):
    adapter = object.__new__(SolidWorksAdapter)
    adapter.sw = SimpleNamespace(_app=SimpleNamespace(GetProcessID=lambda: 42, GetDocumentCount=lambda: 0))
    tracker = adapter.standalone_memory = sw_memory.StandaloneMemory()
    monkeypatch.setattr(sw_memory, "client_memory_snapshot",
                        lambda: dict(client_mb=40, client_com_interfaces=5, system_commit_mb=12000))
    monkeypatch.setattr("cadmcp.adapters.solidworks.resource_counts.host_resources", lambda pid: {})
    adapter._process_memory_mb = lambda: 1000 + tracker.boundaries
    adapter._open_documents = lambda: {}
    adapter._unload_release_documents = lambda paths: None
    for _ in range(2000):
        with adapter._close_opened_documents():
            pass
    rows = tracker.summary["recent_unloads"]
    assert len(rows) == 16 and rows[0]["boundary"] == 1985
    assert tracker.summary["unload_trend"]["rising"] == ["solidworks_mb"]
    assert tracker.summary["unload_trend"]["metrics"]["solidworks_mb"]["delta"] == 15
    assert rows[-1] == dict(boundary=2000, pid=42, solidworks_mb=3000, documents=0,
                            client_mb=40, client_com_interfaces=5, system_commit_mb=12000)
    adapter.sw._app.GetProcessID = lambda: 43
    with adapter._close_opened_documents():
        pass
    assert [row["pid"] for row in tracker.summary["recent_unloads"]] == [43]


def test_project_unloads_separate_process_growth_and_system_noise(svc, monkeypatch):
    svc.change_begin("UnloadTrend")
    _mock_verified_drawings(svc, monkeypatch)
    adapter = svc._target(svc._session().target_id).adapter
    sampler = SimpleNamespace(boundary=lambda: (1000, 1000))
    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(42), raising=False)
    monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(sampler), raising=False)

    def sample():
        count = len(svc._models())
        return dict(client_mb=80, client_pid=4, client_com_interfaces=2 + count,
                    system_commit_mb=6000 + count * 10)

    monkeypatch.setattr(adapter, "project_client_memory", sample, raising=False)
    result = svc.drawing_pool.run(svc, _project()[0])
    stats = result["memory"]["commit_samples"]
    assert [s["boundary"] for s in stats["recent_unloads"]] == list(range(1, 9))
    trend = stats["unload_trend"]
    assert trend["rising"] == ["client_com_interfaces", "system_commit_mb", "other_commit_mb"]
    assert trend["metrics"]["other_commit_mb"]["delta"] == 70
    assert json.loads(Path(result["progress"]).read_text("utf8"))["memory"]["commit_samples"] == stats


def test_unload_trend_excludes_retries_gaps_and_changed_document_count():
    from cadmcp.memory_trend import record_unload

    summary = {}

    def observe(i, sw, docs=0):
        record_unload(summary, dict(pid=42, boundary=i, solidworks_mb=sw, documents=docs,
                                    client_mb=40, system_commit_mb=5000 + sw))
        return summary["unload_trend"]

    for i in range(1, 6):
        trend = observe(i, 1000 + i)
    assert trend["rising"] == ["solidworks_mb", "system_commit_mb"]
    assert observe(5, 1000)["rising"] == []
    assert len(summary["recent_unloads"]) == 5
    assert observe(7, 1001)["samples"] == 1
    assert observe(8, 1002, 1)["samples"] == 1
    assert observe(9, 1002, 1)["metrics"]["solidworks_mb"]["consecutive_rises"] == 0


@pytest.mark.parametrize("recovered", [True, False])
def test_pinned_pressure_separates_client_host_and_other_commit(monkeypatch, recovered):
    free = dict(available_ram_mb=12000, available_commit_mb=7500)
    monkeypatch.setattr(drawing_pool, "_available", lambda: free.copy())
    ticks = iter([10., 10., 11.])
    monkeypatch.setattr(drawing_pool, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    samples = [dict(client_pid=22, solidworks_mb=sw, client_mb=client, other_commit_mb=other,
                    system_commit_mb=sw+client+other)
               for sw, client, other in [(16000, 200, 8000), (16000, 150, 8000), (15980, 150, 8030)]]
    adapter = SimpleNamespace(_project_pid=42, release_project_references=Mock(),
                              wait_project_memory=Mock(side_effect=lambda *_: free.update(
                                  available_commit_mb=8000 if recovered else 7500)),
                              standalone_memory=SimpleNamespace(summary={"attempts": 3}),
                              project_pressure_sample=Mock(side_effect=samples))
    pool = drawing_pool.ProjectDrawings({"memory_wait_s": 1, "assembly_step_mb": 2560})
    if recovered:
        pool.require_document_headroom(adapter, assembly=True)
    else:
        with pytest.raises(CadError) as exc:
            pool.require_document_headroom(adapter, assembly=True)
        assert exc.value.details["pinned_cleanup"] == adapter.standalone_memory.summary["last_pinned_cleanup"]
        assert exc.value.details["shortfall_mb"]["available_commit_mb"] == 180
    report = adapter.standalone_memory.summary["last_pinned_cleanup"]
    assert report["pid"] == 42 and report["after_release"] == samples[1]
    assert report["change_mb"] == dict(solidworks_mb=-20, client_mb=-50, other_commit_mb=30, system_commit_mb=-40)
    assert adapter.standalone_memory.summary["attempts"] == 3
    adapter.release_project_references.assert_called_once_with(42)
    assert adapter.project_pressure_sample.call_count == 3


def test_direct_build_preserves_existing_case_variant(svc):
    svc.change_begin("DistinctNames")
    jobs, _, _ = _project()
    part = jobs[0].part
    file = Path(svc.build(part)["file"])
    before = file.read_bytes()
    with pytest.raises(CadError, match="differs only in case"):
        svc.build(part.model_copy(update={"name": part.name.swapcase()}))
    assert file.read_bytes() == before
    with pytest.raises(CadError, match="invalid part filename"):
        svc.build(part.model_copy(update={"name": "CON"}))


def test_phase_resources_keep_signed_deltas_and_ignore_missing_samples(monkeypatch):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    sample = dict(client_pid=7, client_mb=50, system_commit_mb=2200, solidworks_handles=120,
                  solidworks_gdi=10, client_com_interfaces=1)
    budget = drawing_pool._ProjectHeadroom(drawing_pool.ProjectConfig(),
        SimpleNamespace(project_client_memory=lambda: sample), SimpleNamespace(boundary=lambda: (900, 900)),
        SimpleNamespace(data={}))
    for handles in (120, 175, 155):
        sample["solidworks_handles"] = handles
        budget.check("assembly", "review_assembly_drawing")
    del sample["solidworks_gdi"]
    sample["solidworks_handles"] = 140
    budget.measure()
    stats = budget.history["phases"]["review_assembly_drawing"]["resources"]
    assert stats["solidworks_handles"] == dict(samples=3, net_change=20, max_increase=55)
    assert stats["solidworks_gdi"]["samples"] == 2
    assert "solidworks_user" not in stats
    assert "review_assembly" not in budget.history["phases"]


@pytest.mark.parametrize("mode", ["recover", "persistent", "changed", "limit", "disabled"])
def test_projected_limit_collects_once_only_after_save(svc, monkeypatch, mode):
    svc.change_begin("Projected")
    jobs = _project()[0][:2]
    adapter = svc._target().adapter
    pool = drawing_pool.ProjectDrawings({"memory_wait_s": 0 if mode == "disabled" else 2})
    sampler = Mock()
    released = []

    def boundary():
        current = 1000
        if svc._models() and (not released or mode == "persistent"):
            current = 4500 if mode == "limit" else 2500
        return current, current

    def release(pid):
        journal = json.loads(Path(pool.snapshot["progress"]).read_text(encoding="utf8"))
        if journal["stage"] == "saved":
            # Independent end-of-project cleanup after successful recovery.
            assert mode == "recover" and released == [345] and len(journal["completed"]) == 4
            return
        assert journal["stage"] == "waiting_memory"
        part, = journal["completed"]
        assert part["name"] == jobs[0].part.name
        assert not released
        released.append(pid)
        if mode == "changed":
            Path(part["file"]).write_bytes(b"changed during collection")

    sampler.boundary.side_effect = boundary
    pins = Mock(return_value=nullcontext(345))
    wait = Mock(side_effect=AssertionError("no sleep for process shortfall"))
    for key, value in dict(single_project=pins, project_memory=lambda pid: nullcontext(sampler),
                           release_project_references=release, wait_project_memory=wait,
                           memory_hard_limit_mb=4500).items():
        monkeypatch.setattr(adapter, key, value, raising=False)
    _mock_verified_drawings(svc, monkeypatch)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=15000, available_commit_mb=15000))
    if mode == "recover":
        result = pool.run(svc, jobs)
        assert len(result["created"]) == 4 and result["memory"]["recoveries"] == 1
        assert result["memory"]["waiting_before"]["process_shortfall_mb"] == 49
    else:
        with pytest.raises(CadError, match="saved model changed" if mode == "changed" else "memory reserve"):
            pool.run(svc, jobs)
        assert len(svc._models()) == 1
    assert released == ([] if mode in ("limit", "disabled") else [345])
    pins.assert_called_once()
    wait.assert_not_called()


def _assembly_repeat_sample():
    return dict(change_id="previous", fingerprint="f"*64, pid=345, target="sw2024",
                host=dict(pid=345, started="2026-12-15T10:57:43Z", revision="32.5.0"), stage="complete",
                reused=[], remaining=[], workspace_inputs={},
                completed=[dict(kind=k, pid=345) for k in ("part", "assembly", "drawing", "drawing")],
                memory=dict(max_growth_mb=dict(assembly=1048),
                            phases={k: dict(steps=1, max_increment_mb=1048 if k == "assembly" else 190)
                                    for k in drawing_pool._ASSEMBLY_PHASES}))


def test_assembly_repeat_budget_only_for_matching_host_and_spec():
    prior = _assembly_repeat_sample()
    sample = drawing_pool.AssemblyCalibration.from_journal(prior)
    config = drawing_pool.ProjectConfig(assembly_calibration=sample)
    current = dict(prior, change_id="current")
    budget = drawing_pool._step_budget
    assert budget(config, {}, "assembly", "assembly", current) == 2620
    assert budget(config, {}, "assembly", "assembly", prior) == 4096
    assert budget(config, {}, "assembly", None, current) == 4096
    assert budget(config, {}, "document", "drawing", current) == 2048
    assert budget(config, {"max_growth_mb": {"assembly": 1351}}, "assembly", "interference", current) == 3378
    history = {"max_growth_mb": {"assembly": 1351}, "phases": {"review_assembly_drawing": {"max_increment_mb": 352}}}
    assert budget(config, history, "assembly", "review_assembly", current) == 2620
    history["phases"]["review_assembly_drawing"]["max_increment_mb"] = 1300
    assert budget(config, history, "assembly", "review_assembly", current) == 3250
    assert budget(config, {"max_growth_mb": {"assembly": 2500}}, "assembly", "review_assembly", current) == 3125
    assert config.reserve_mb == 5120
    for changes in [dict(host=dict(prior["host"], started="new")), dict(host=dict(prior["host"], revision="32.6")),
                    dict(target="other"), dict(pid=44), dict(fingerprint="1"*64), dict(workspace_inputs={"a": "b"})]:
        assert budget(config, {}, "assembly", "assembly", current | changes) == 4096


@pytest.mark.parametrize("problem", ["partial", "reused", "different_pid", "unknown", "false_peak", "no_review"])
def test_assembly_repeat_rejects_incomplete_evidence(problem):
    journal = _assembly_repeat_sample()
    if problem == "partial":
        journal["stage"] = "low_memory"
    elif problem == "reused":
        journal["reused"] = ["part"]
    elif problem == "different_pid":
        journal["completed"][0]["pid"] = 3
    elif problem == "unknown":
        journal["workspace_inputs"] = {"external": "part"}
    elif problem == "false_peak":
        journal["memory"]["max_growth_mb"]["assembly"] = 100
    else:
        del journal["memory"]["phases"]["review_assembly"]
    with pytest.raises(ValueError):
        drawing_pool.AssemblyCalibration.from_journal(journal)


def test_drawing_job_requires_its_own_part():
    jobs, _, _ = _project()
    with pytest.raises(ValueError, match="its own part"):
        DrawingJob(part=jobs[0].part, drawing=jobs[1].drawing)

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp import drawing_review
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import drawing_pool, project_progress
from cadmcp.gateway.service import WorkingNativeInputs
from cadmcp.release import ExternalNativeReferences
from project_queue_stress import jobs


@pytest.mark.parametrize("fault", [None, "missing", "corrupt", "redirect", "order", "tail", "model"])
def test_paged_resume_checks_pages_and_registered_files(svc, monkeypatch, fault):
    svc.change_begin("Paging")
    monkeypatch.setattr(project_progress, "_PAGE_SIZE", 2)
    items = [job.part for job in jobs(5)]
    names = [p.name for p in items]
    active = svc._models()
    progress = project_progress.ProjectProgress(svc._session(), items, names, False, active)
    for part in items[:3]:
        svc.build(part)
        progress.record(SimpleNamespace(info=project_progress._verified_model(part.name, active)))
    data = json.loads(progress.path.read_bytes())
    assert data["completed_count"] == 3 and data["remaining_count"] == 2
    page = progress._page_path(data["receipt_pages"][0])
    if fault == "missing":
        page.unlink()
    if fault == "corrupt":
        page.write_bytes(b"[]")
    if fault == "redirect":
        data["receipt_pages"][0] = "../outside"
        progress.path.write_text(json.dumps(data))
    if fault == "order":
        data["tail"][0]["name"] = names[1]
        progress.path.write_text(json.dumps(data))
    if fault == "tail":
        data["tail"] = [None]
        progress.path.write_text(json.dumps(data))
    if fault == "model":
        active[names[0]].file.write_bytes(b"changed")
    if fault:
        with pytest.raises(CadError):
            project_progress.ProjectProgress(svc._session(), items, names, True, active)
        return
    resumed = project_progress.ProjectProgress(svc._session(), items, names, True, active)
    assert resumed.records == progress.records
    resumed.save("low_memory")
    saved = json.loads(progress.path.read_bytes())
    assert saved["remaining"] == names[3:] and saved["completed"] == progress.records


def test_page_rewrite_for_bom_keeps_previous_index_until_publish(svc, monkeypatch):
    svc.change_begin("PagingBOM")
    monkeypatch.setattr(project_progress, "_PAGE_SIZE", 2)
    items = [job.part for job in jobs(4)]
    names = [p.name for p in items]
    active = svc._models()
    progress = project_progress.ProjectProgress(svc._session(), items, names, False, active)
    for part in items[:2]:
        svc.build(part)
        progress.record(SimpleNamespace(info=project_progress._verified_model(part.name, active)))
    previous = progress.path.read_bytes()
    old_page = progress._page_path(json.loads(previous)["receipt_pages"][0])
    old_hash = _sha256(old_page)
    path = active[names[0]].file
    before = _sha256(path)
    path.write_bytes(b"updated BOM")
    progress.apply_bom_edits(dict(workspace_bom_properties=[
        dict(file=path.name, before_sha256=before, after_sha256=_sha256(path))]))
    replace = project_progress.os.replace

    def interrupt(src, dst):
        if dst == progress.path:
            raise OSError("interrupted index update")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(project_progress.os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            progress.save("saved")
    assert progress.path.read_bytes() == previous and _sha256(old_page) == old_hash
    with pytest.raises(CadError, match="saved model changed"):
        project_progress.ProjectProgress(svc._session(), items, names, True, active)
    progress.save("saved")
    resumed = project_progress.ProjectProgress(svc._session(), items, names, True, active)
    assert resumed.records[0]["sha256"] == _sha256(path)


@pytest.mark.parametrize("fault", [None, "pdf", "evidence", "plan", "changed", "pending", "tight", "tight_pdf"])
def test_interrupted_review_reuses_only_verified_unchanged_part_drawings(svc, monkeypatch, fault):
    svc.change_begin("ReviewRestart")
    adapter = svc._target().adapter
    work = list(jobs(2))
    calls = []
    caps = adapter.capabilities()
    monkeypatch.setattr(adapter, "tracks_native_specs", True)
    monkeypatch.setattr(adapter, "capabilities", lambda: {**caps, "drawing.native_layout": "native"})
    monkeypatch.setattr(adapter, "single_project", lambda: nullcontext(345), raising=False)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    monkeypatch.setattr(drawing_review, "render_sheet_previews", lambda *_: [])
    monkeypatch.setattr(drawing_review, "review_html", lambda *_: "test")

    def inputs(session, adapter, model, models):
        part = models[model.spec.model]
        return WorkingNativeInputs({model.file: {part.file}}, {p.name: _sha256(p) for p in (part.file, model.file)},
                                   ExternalNativeReferences({}, {}))

    def read(session, adapter, model, *args, **kwargs):
        calls.append(model.name)
        owner = svc._models()[model.spec.model]
        return dict(dangling=int(fault == "pending" and len(calls) == 1), name=model.name, file=str(model.file),
                    native_sha256={str(path): _sha256(path) for path in (owner.file, model.file)})

    def export(*args, destination, **kwargs):
        destination.write_bytes(b"test export")
        model = args[2]
        owner = svc._models()[model.spec.model]
        return str(destination), dict(sha256=_sha256(destination), drawing_file=str(model.file),
                                      native_sha256={str(path): _sha256(path) for path in (owner.file, model.file)})

    monkeypatch.setattr(svc, "_registered_drawing_inputs", inputs)
    monkeypatch.setattr(svc, "_verify_working_drawing_lengths", read)
    monkeypatch.setattr(svc, "_verify_project_drawing_pdf", export)
    with pytest.raises(CadError, match="stopped at project boundary"):
        svc.drawing_pool.run(svc, work, cancelled=lambda: bool(calls))
    first, = calls
    model = svc._models()[first]
    cache = svc.drawing_pool._review
    if fault == "pending":
        assert not cache._receipts
    else:
        _, pdf, _ = cache._receipts[first]
    if fault == "changed":
        model.file.write_bytes(b"changed")
        with pytest.raises(CadError, match="saved model changed"):
            svc.drawing_pool.run(svc, work, resume=True)
        cache.close()
        return
    if fault in ("tight", "tight_pdf"):
        monitor = SimpleNamespace(boundary=lambda: (500, 500))
        monkeypatch.setattr(adapter, "project_memory", lambda pid: nullcontext(monitor), raising=False)

        def available():
            room = 16000 if cache.reused else 6000
            return dict(available_ram_mb=room, available_commit_mb=room)

        monkeypatch.setattr(drawing_pool, "_available", available)
    if fault == "tight_pdf":
        pdf.write_bytes(b"changed")
        with pytest.raises(CadError, match="paused at memory reserve") as error:
            svc.drawing_pool.run(svc, work, resume=True)
        assert error.value.details["stage"] == "review/" + first
        assert calls == [first] and not cache.reused
        cache.close()
        return
    if fault == "pdf":
        pdf.write_bytes(b"changed")
    if fault == "evidence":
        pdf.with_suffix(".json").write_bytes(b"{}")
    if fault == "plan":
        model.resolved.notes.append("changed")
    result = svc.drawing_pool.run(svc, work, resume=True)
    assert result["resumed"] == 4 and result["review"]["verified_pdfs"] == 2
    reused = fault in (None, "tight")
    assert result["review"]["reused_part_reviews"] == int(reused)
    assert calls.count(first) == (1 if reused else 2)
    assert not cache._receipts
    assert (Path(result["review"]["report"]).parent / "001.pdf").read_bytes() == b"test export"


@pytest.mark.parametrize("fault", [None, "host", "path", "dirty", "dependency", "preload", "closed", "export"])
def test_sw_part_review_uses_one_readonly_activation(tmp_path, monkeypatch, fault):
    from contextlib import contextmanager
    from unittest.mock import Mock
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter

    sw = SolidWorksAdapter.__new__(SolidWorksAdapter)
    sw.sw = Mock()
    sw._project_pid = 32
    sw.sw._app.GetDocumentCount.return_value = 0
    sw.sw._app.GetProcessID.return_value = 32
    drawing, part = tmp_path / "a.SLDDRW", tmp_path / "a.SLDPRT"
    document = Mock()
    document.model.GetPathName.return_value = str(drawing)
    document.model.GetSaveFlag.return_value = False
    document.native_references.return_value = ([part], [])
    events = []

    @contextmanager
    def open_readonly(path, refs, *, readonly):
        assert path == drawing and refs == {part} and readonly
        events.append("open")
        try:
            yield document
        finally:
            events.append("unload")

    monkeypatch.setattr(sw, "_cold_saved_native", lambda *args: nullcontext())
    monkeypatch.setattr(sw, "_release_drawing", open_readonly)
    monkeypatch.setattr(sw, "_native_document", lambda *args, **kwargs: pytest.fail("second open"))
    monkeypatch.setattr(sw, "_close_opened_documents", nullcontext)
    monkeypatch.setattr(sw, "_drawing_layout", lambda ex: "layout")
    monkeypatch.setattr(sw, "_read_native_document", lambda ex: "native")
    monkeypatch.setattr(sw, "_open_documents", lambda: {} if fault == "closed" else {drawing: document.model})
    emit = Mock()
    monkeypatch.setattr(sw, "_export_document", emit)
    with sw.project_part_review(drawing, {part}) as review:
        assert sw.read_project_drawing(drawing, {part}, review=review) == ("layout", "native")
        if fault == "host":
            sw.sw._app.GetProcessID.return_value = 33
        if fault == "path":
            document.model.GetPathName.return_value = str(part)
        if fault == "dirty":
            document.model.GetSaveFlag.return_value = True
        if fault == "dependency":
            document.native_references.side_effect = [([part], []), ([], ["missing"])]
        if fault == "export":
            emit.side_effect = OSError("print failed")
        out = tmp_path / "a.pdf"
        preload = (part,) if fault == "preload" else ()
        with pytest.raises((CadError, OSError)) if fault else nullcontext():
            _, graph = sw.export_working_pdf(drawing, out, preload, {drawing: {part}}, review=review)
            assert graph.loaded == {drawing: {part}}
        assert events == ["open"]
        if fault in (None, "dependency", "export"):
            emit.assert_called_once_with(drawing, "pdf", out, opened=document)
        else:
            emit.assert_not_called()
    assert events == ["open", "unload"]
    assert review.document is None
    with pytest.raises(CadError):
        sw.read_project_drawing(drawing, {part}, review=review)


@pytest.mark.parametrize("pid,count,parts", [(None, 0, ["a.SLDPRT"]), (5, 1, ["a.SLDPRT"]),
                                              (5, 0, ["a.SLDASM"]), (5, 0, ["a.SLDPRT", "b.SLDPRT"])])
def test_part_review_never_borrows_an_existing_session(pid, count, parts):
    from unittest.mock import Mock
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter

    sw = SolidWorksAdapter.__new__(SolidWorksAdapter)
    sw.sw = Mock()
    sw._project_pid = pid
    sw.sw._app.GetDocumentCount.return_value = count
    with sw.project_part_review(Path("a.SLDDRW"), set(map(Path, parts))) as handle:
        assert handle is None
    sw.sw._app.GetProcessID.assert_not_called()


@pytest.mark.parametrize("extension", ["SLDPRT", "SLDASM"])
def test_sw_project_review_shares_one_readonly_drawing(monkeypatch, extension):
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter

    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    drawing, part = Path("a.SLDDRW"), Path("a." + extension)
    active = object()
    seen = []

    def release(path, refs, *, readonly):
        assert (path, refs, readonly) == (drawing, {part}, True)
        seen.append("open")
        return nullcontext(active)

    def saved(path, refs):
        assert (path, refs) == (drawing, {part})
        seen.append("saved")
        return nullcontext()

    monkeypatch.setattr(adapter, "_cold_saved_native", saved)
    monkeypatch.setattr(adapter, "_release_drawing", release)
    monkeypatch.setattr(adapter, "_drawing_layout", lambda ex: ("layout", ex))
    monkeypatch.setattr(adapter, "_read_native_document", lambda ex: ("native", ex))
    assert adapter.read_project_drawing(drawing, {part}) == (("layout", active), ("native", active))
    assert seen == ["saved", "open"]


@pytest.mark.parametrize("project,external,expected", [(True, False, "shared"), (True, True, "split"),
                                                       (False, False, "split")])
def test_registered_assembly_review_selects_only_isolated_project(svc, monkeypatch, project, external, expected):
    from project_queue_stress import project_drawings

    svc.change_begin("AssemblyReview")
    pairs, assembly, drawing = project_drawings()
    for part, _ in pairs:
        svc.build(part)
    model = Path(svc.build(assembly)["file"])
    sheet = Path(svc.build(drawing)["file"])
    adapter = svc._target().adapter
    capabilities = adapter.capabilities()
    monkeypatch.setattr(adapter, "capabilities", lambda: {**capabilities, "drawing.native_layout": "native"})
    inputs = WorkingNativeInputs({sheet: {model}}, {}, ExternalNativeReferences({}, {model: {model.with_name("external.SLDPRT")}} if external else {}))
    monkeypatch.setattr(svc, "_registered_drawing_inputs", lambda *_: inputs)
    monkeypatch.setattr(svc, "_verify_working_native_inputs", lambda *a, **kw: {})
    cache = SimpleNamespace(restore=lambda *args: False) if project else None

    class ReaderSelected(Exception):
        pass

    def stop(which, path, direct):
        assert path == sheet and direct == {model}
        raise ReaderSelected(which)

    monkeypatch.setattr(adapter, "read_project_drawing", lambda *args: stop("shared", *args), raising=False)
    monkeypatch.setattr(adapter, "read_published_drawing_layout", lambda *args: stop("split", *args))
    with pytest.raises(ReaderSelected, match=expected):
        svc.prepare_review(_project_review=cache)

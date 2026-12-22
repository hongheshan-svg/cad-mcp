"""Resuming a long queue should not replace immutable, already published pages."""
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import project_progress as progress
from project_queue_stress import jobs


@pytest.mark.parametrize("target", ["document", "sidecar"])
def test_pending_verification_rejects_redirected_files_even_with_matching_bytes(svc, monkeypatch, target):
    svc.change_begin("SavedFiles")
    part = next(jobs(1)).part
    result = svc.build(part)
    model = svc._models()[part.name]
    receipt = progress.PendingBuild.capture(model, result, dict(name=part.name, kind=part.kind, file=result["file"]))
    receipt.verify(svc._models())
    redirected = model.file if target == "document" else model.file.with_name(model.name + ".spec.json")
    lstat = Path.lstat

    def redirected_stat(path):
        if path == redirected:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_size=128)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", redirected_stat)
    with pytest.raises(CadError, match="pending model changed|redirected project spec"):
        receipt.verify(svc._models())


@pytest.mark.parametrize("fault", ["locked", "corrupt", "missing", "model"])
def test_resume_from_standalone_pause_reuses_only_identical_pages(svc, monkeypatch, fault):
    svc.change_begin("ResumePages")
    monkeypatch.setattr(progress, "_PAGE_SIZE", 2)
    items = [job.part for job in jobs(7)]
    names = [item.name for item in items]
    models = svc._models()

    def open_batch(resume):
        return progress.ProjectProgress(svc._session(), items, names, resume, models)

    def append(batch, item):
        svc.build(item)
        batch.record(SimpleNamespace(info=progress._verified_model(item.name, models)))

    batch = open_batch(False)
    for item in items[:5]:
        append(batch, item)
    pages = [batch._page_path(digest) for digest in json.loads(batch.path.read_bytes())["receipt_pages"]]
    original = [p.read_bytes() for p in pages]
    batch.save("low_memory")
    assert "receipt_pages" not in json.loads(batch.path.read_bytes())
    if fault == "model":
        models[names[0]].file.write_bytes(b"changed")
        with pytest.raises(CadError, match="saved model changed"):
            open_batch(True)
        return
    if fault == "corrupt":
        pages[1].write_bytes(b"!" * len(original[1]))
    elif fault == "missing":
        pages[1].unlink()

    writes = []
    replace = progress.os.replace

    def observe(src, dst):
        if Path(dst).suffix == ".receipts":
            if fault == "locked" and dst in pages:
                raise PermissionError("readable page open by another reader")
            writes.append(dst)
        return replace(src, dst)

    monkeypatch.setattr(progress.os, "replace", observe)
    resumed = open_batch(True)
    append(resumed, items[5])
    updated = json.loads(resumed.path.read_bytes())
    latest = resumed._page_path(updated["receipt_pages"][-1])
    assert writes == ([latest] if fault == "locked" else [pages[1], latest])
    assert [p.read_bytes() for p in pages] == original
    assert open_batch(True).records == resumed.records

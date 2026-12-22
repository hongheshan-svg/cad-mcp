"""Only publish the native documents and preview bytes that passed the batch checks."""
from contextlib import closing
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from test_checked_build import begin, steps


def test_model_unload_cannot_substitute_an_unmeasured_version(svc, monkeypatch):
    change = begin(svc)
    adapter = svc._target().adapter
    original = adapter.build_part
    unload = adapter.unload_generated

    def measured(spec, resolved, out_dir):
        result = original(spec, resolved, out_dir)
        result.measured.update(source="cad", volume_mm3=1234)
        return result

    def changed(paths):
        unload(paths)
        if paths and paths[0].is_file():
            paths[0].write_bytes(b"a different part after measurement")

    monkeypatch.setattr(adapter, "build_part", measured)
    monkeypatch.setattr(adapter, "unload_generated", changed)
    part = dict(steps()[0], expect={"volume_mm3": 1234})
    request = CheckedBuild(change_id=change, dry_run=False, steps=[part])
    with pytest.raises(CadError, match="document changed") as rejection:
        build_checked(svc, request)
    detail = rejection.value.details
    assert detail["rolled_back"] and not detail["completed"]
    row, = detail["report"]["steps"]
    assert row["status"] == "failed" and "volume_mm3" in row["unverified"]
    assert row["mismatch"] == ["volume_mm3"] and "cad" not in row
    assert not svc._models() and not list(svc._session().work.iterdir())


@pytest.mark.parametrize("fault", ["drawing", "working_pdf", "snapshot", "page", "missing_page", "later_step"])
@pytest.mark.parametrize("rehearse", [False, True])
def test_checked_print_must_still_match_after_unload_and_later_steps(svc, monkeypatch, fault, rehearse):
    change = begin(svc)
    session = svc._session()
    adapter = svc._target().adapter
    original_build = svc._build
    original_unload = adapter.unload_generated
    baseline = session.work / "existing.txt"
    baseline.write_bytes(b"kept")
    pdf = session.work / "Base_DRW.pdf"
    changed = []

    def build(spec, **kwargs):
        result = original_build(spec, **kwargs)
        if spec.kind == "drawing":
            with closing(pdfium.PdfDocument.new()) as doc:
                doc.new_page(400, 200).close()
                doc.new_page(400, 200).close()
                doc.save(pdf)
            result.update(drawing_pdf=str(pdf), drawing_pdf_inspection=dict(
                file=str(pdf), sha256=_sha256(pdf), page_count=2))
        elif changed and fault == "later_step":
            changed[0].write_bytes(b"stale PDF from a later step")
        return result

    def unload(paths):
        original_unload(paths)
        if changed or not pdf.is_file():
            return
        snapshot, = session.out.rglob("001.pdf")
        page, = session.out.rglob("001-p002.png")
        assert _sha256(snapshot) == _sha256(pdf)
        changed.append(snapshot)
        if fault == "missing_page":
            page.unlink()
        elif fault != "later_step":
            targets = {"drawing": paths[0], "working_pdf": pdf, "snapshot": snapshot, "page": page}
            targets[fault].write_bytes(b"stale")

    monkeypatch.setattr(svc, "_build", build)
    monkeypatch.setattr(adapter, "unload_generated", unload)
    part, assembly, drawing, _ = steps()
    request = CheckedBuild(change_id=change, dry_run=False, rehearse=rehearse,
                           steps=[part, dict(drawing, expect={"pdf_pages": 2}), assembly])
    with pytest.raises(CadError) as rejection:
        build_checked(svc, request)
    assert changed and rejection.value.code == CHECKS_NOT_PASSED
    detail = rejection.value.details
    assert detail["rolled_back"] and detail["failed"]["name"] == "Base_DRW"
    assert not detail["failed"]["expectation"]["ok"]
    assert "Base_DRW" not in {row["name"] for row in detail["completed"]}
    report = detail["report"]
    assert report["outcome"] == "rolled_back" and report["failed_step"] == 2
    assert report["steps"][1]["unverified"] == ["pdf_pages"]
    assert report["steps"][1]["mismatch"] == ["pdf_pages"]
    assert report == session.history()[-1]["result"]["report"]
    assert list(session.work.iterdir()) == [baseline] and baseline.read_bytes() == b"kept"
    assert not svc._models() and not list(session.out.rglob("*.png")) and not list(session.out.rglob("*.pdf"))

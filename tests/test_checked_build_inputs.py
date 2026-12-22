"""A checked print must still describe the registered native models it consumed."""
from contextlib import closing
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from test_checked_build import begin, steps


def _print(svc, monkeypatch):
    build = svc._build

    def printed(spec, **kwargs):
        result = build(spec, **kwargs)
        if spec.kind == "drawing":
            pdf = Path(result["file"]).with_suffix(".pdf")
            with closing(pdfium.PdfDocument.new()) as doc:
                doc.new_page(400, 200).close()
                doc.save(pdf)
            result.update(drawing_pdf=str(pdf), drawing_pdf_inspection=dict(
                file=str(pdf), sha256=_sha256(pdf), page_count=1))
        return result

    monkeypatch.setattr(svc, "_build", printed)


@pytest.mark.parametrize("sheet,changed", [("Base", "Base"), ("Stage", "Stage"), ("Stage", "Base")])
def test_checked_print_rejects_changed_existing_model_or_component(svc, monkeypatch, sheet, changed):
    change = begin(svc)
    build_checked(svc, CheckedBuild(change_id=change, dry_run=False, steps=steps()[:2]))
    session = svc._session()
    source = svc._models()[changed].file
    before = _sha256(source)
    adapter = svc._target().adapter
    unload = adapter.unload_generated
    _print(svc, monkeypatch)

    def replace(paths):
        unload(paths)
        if list(session.out.rglob("001.pdf")):  # skip the subsequent rollback unload
            source.write_bytes(b"same filename, different geometry")

    monkeypatch.setattr(adapter, "unload_generated", replace)
    drawing = dict(spec=dict(kind="drawing", model=sheet), expect=dict(pdf_pages=1))
    request = CheckedBuild(change_id=change, dry_run=False, steps=[drawing])
    with pytest.raises(CadError, match=changed) as rejection:
        build_checked(svc, request)
    assert rejection.value.code == CHECKS_NOT_PASSED
    detail = rejection.value.details
    assert detail["rolled_back"] and not detail["completed"]
    assert detail["failed"]["name"] == sheet+"_DRW"
    row, = detail["report"]["steps"]
    assert row["status"] == "failed" and row["unverified"] == ["pdf_pages"]
    assert row["mismatch"] == ["pdf_pages"] and "pdf_pages" not in row
    assert _sha256(source) == before and set(svc._models()) == {"Base", "Stage"}
    assert not list(session.out.rglob("*.pdf")) and not list(session.out.rglob("*.png"))

    monkeypatch.setattr(adapter, "unload_generated", unload)
    result = build_checked(svc, request)
    assert result["ok"] and result["steps"][0]["expectation"]["ok"]


def test_checked_assembly_print_rejects_stale_registered_child_before_cad(svc, monkeypatch):
    change = begin(svc)
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "tracks_native_specs", True)
    build_checked(svc, CheckedBuild(change_id=change, dry_run=False, steps=steps()[:2]))
    source = svc._models()["Base"].file
    source.write_bytes(b"new revision before this batch")
    before = len(svc._session().checkpoints)
    monkeypatch.setattr(adapter, "build_drawing", lambda *a: pytest.fail("stale child reached CAD"))
    with pytest.raises(CadError, match="Base") as rejection:
        build_checked(svc, CheckedBuild(change_id=change, dry_run=False, steps=[steps()[3]]))
    assert rejection.value.code == CHECKS_NOT_PASSED
    assert source.read_bytes() == b"new revision before this batch"
    assert len(svc._session().checkpoints) == before

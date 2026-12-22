"""A registered review must use the recorded revision, including after native unload."""
from contextlib import closing
import json
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from test_checked_build import begin, steps


@pytest.fixture
def registered(svc, monkeypatch):
    change = begin(svc)
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "tracks_native_specs", True)
    part, assembly, _, drawing = steps()
    build_checked(svc, CheckedBuild(change_id=change, dry_run=False, steps=[part, assembly, drawing]))
    paths = {name: model.file for name, model in svc._models().items()}
    refs = {paths["Stage_DRW"]: [str(paths["Stage"])], paths["Stage"]: [str(paths["Base"])]}
    monkeypatch.setattr(adapter, "references", lambda path: refs.get(path, []))
    caps = {**adapter.capabilities(), "drawing.native_layout": "full"}
    monkeypatch.setattr(adapter, "capabilities", lambda: caps)

    def print_page(adapter, drawing, pdf, preload, inputs, **kwargs):
        with closing(pdfium.PdfDocument.new()) as doc:
            doc.new_page(400, 200).close()
            doc.save(pdf)
        return dict(page_count=1, loaded_native_references={str(p): items for p, items in refs.items()})

    def lengths(session, adapter, model, inputs, **kwargs):
        return dict(native_sha256={str(session.work / p): digest for p, digest in inputs.native_sha256.items()})

    monkeypatch.setattr(svc, "_export_work_pdf", print_page)
    monkeypatch.setattr(svc, "_verify_working_drawing_lengths", lengths)
    return adapter, paths


@pytest.mark.parametrize("changed", ["Base", "Stage", "Stage_DRW"])
def test_review_rejects_same_name_replacement_during_close(svc, registered, monkeypatch, changed):
    adapter, paths = registered
    first = svc.prepare_review(assemblies=[])
    assert first["verified_pdfs"] == 1 and len(first["sheet_previews"]) == 1
    archive = Path(first["sheet_previews"][0]["pdf"])
    digest = _sha256(archive)

    def close(documents):
        assert paths[changed] in documents
        with paths[changed].open("ab") as out:
            out.write(b"\n")

    monkeypatch.setattr(adapter, "prepare_edit_measurement", close)
    second = svc.prepare_review(assemblies=[])
    assert second["verified_pdfs"] == 0 and not second["sheet_previews"]
    row, = json.loads(Path(second["evidence"]).read_bytes())["drawings"]
    assert row["native"]["status"] == "failed" and row["pdf"]["status"] == "skipped"
    assert changed in row["native"]["error"]["message"]
    assert not list(Path(second["report"]).parent.glob("*.pdf"))
    assert _sha256(archive) == digest


def test_verify_drawing_requires_registered_component_revision(svc, registered):
    _, paths = registered
    assert svc.verify_drawing("Stage_DRW")["native_sha256"][str(paths["Base"])] == _sha256(paths["Base"])
    with paths["Base"].open("ab") as out:
        out.write(b"\n")
    with pytest.raises(CadError, match="Base has changed") as rejection:
        svc.verify_drawing("Stage_DRW")
    assert rejection.value.code == CHECKS_NOT_PASSED


def test_registered_assembly_interference_uses_same_revision_after_close(svc, registered, monkeypatch):
    adapter, paths = registered
    adapter.capabilities().update({"interference.exact": "full", "bom.native": "none"})
    monkeypatch.setattr(adapter, "verifies_native_edit_interference", True)

    def close(documents):
        if documents[0] == paths["Stage"]:
            with paths["Base"].open("ab") as out:
                out.write(b"\n")

    monkeypatch.setattr(adapter, "prepare_edit_measurement", close)
    monkeypatch.setattr(adapter, "measure_edit_interference",
                        lambda *a: pytest.fail("changed assembly component accepted for interference review"))
    # Exercise the assembly separately so a print snapshot cannot mask the stale component.
    models = svc._models()
    row, snapshots = svc._review_assembly(svc._session(), adapter, paths["Stage"], "Stage",
                                         svc._session().out, 1, [], {}, models["Stage"],
                                         {name: model.deps for name, model in models.items()})
    assert not snapshots and row["interference"]["status"] == "failed"
    assert "Base has changed" in row["interference"]["error"]["message"]

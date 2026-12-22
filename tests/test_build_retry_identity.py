"""Same-named drawings need the same registered specifications and workspace components."""
from contextlib import closing
import json
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.gateway.build_retries import review_build_retries
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.ir import AssemblySpec, PartSpec
from test_checked_build import begin, steps


def _failed_print(svc, monkeypatch, name):
    original = svc._build
    counts = iter([2, 1, 1])

    def build(spec, **kwargs):
        result = original(spec, **kwargs)
        if spec.kind == "drawing":
            count = next(counts)
            pdf = Path(result["file"]).with_suffix(".pdf")
            with closing(pdfium.PdfDocument.new()) as doc:
                for _ in range(count):
                    doc.new_page(400, 200).close()
                doc.save(pdf)
            result.update(drawing_pdf=str(pdf), drawing_pdf_inspection=dict(
                file=str(pdf), sha256=_sha256(pdf), page_count=count))
        return result

    monkeypatch.setattr(svc, "_build", build)
    request = CheckedBuild(change_id=svc._session().id, dry_run=False, rehearse=True,
                           steps=[dict(spec=dict(kind="drawing", model=name), expect=dict(pdf_pages=1))])
    with pytest.raises(CadError, match="expectation failed"):
        build_checked(svc, request)
    build_checked(svc, request)
    assert review_build_retries(svc, request.change_id)["status"] == "checks_verified"
    return request


@pytest.mark.parametrize("sheet", ["Base", "Stage"])
def test_changed_registered_hole_location_with_identical_native_summary(svc, monkeypatch, sheet):
    begin(svc)
    part = PartSpec.model_validate(steps()[0]["spec"])
    svc.build(part)
    if sheet == "Stage":
        svc.build(AssemblySpec.model_validate(steps()[1]["spec"]))
    request = _failed_print(svc, monkeypatch, sheet)
    before = {k: _sha256(m.file) for k, m in svc._models().items()}
    revised = part.model_copy(deep=True)
    revised.features[1].positions = [(-80, 5), (80, 5)]
    svc.build(revised)
    # The mock file stores counts and hole labels but omits their locations.
    assert before == {k: _sha256(m.file) for k, m in svc._models().items()}
    build_checked(svc, request)
    review = review_build_retries(svc, request.change_id)
    assert [r["status"] for r in review["retries"]] == ["checks_verified", "design_changed"]


def _workspace_assembly(svc, monkeypatch):
    begin(svc)
    component = svc._session().work / "private_reference.mprt"
    component.write_bytes(b"first component")

    def read(path, source):
        item = svc._source_info("lib:SHCS-M6x16")
        item.source, item.native_configuration = source, "Default"
        return item

    monkeypatch.setattr(svc._target().adapter, "read_component_source", read)
    assembly = AssemblySpec.model_validate(steps()[1]["spec"])
    assembly.components[0].source = "file:"+component.name
    svc.build(assembly)
    return component


def test_retry_binds_file_component_of_registered_assembly(svc, monkeypatch):
    component = _workspace_assembly(svc, monkeypatch)
    request = _failed_print(svc, monkeypatch, "Stage")
    before = _sha256(svc._models()["Stage"].file)
    component.write_bytes(b"another component")
    assert before == _sha256(svc._models()["Stage"].file)
    result = build_checked(svc, request)
    review = review_build_retries(svc, request.change_id)
    assert review["status"] == "design_changed"
    assert component.name not in json.dumps([result["report"], review])


def test_recheck_registered_workspace_component_after_drawing_unload(svc, monkeypatch):
    component = _workspace_assembly(svc, monkeypatch)
    request = _failed_print(svc, monkeypatch, "Stage")
    adapter = svc._target().adapter
    unload = adapter.unload_generated

    def replace(paths):
        unload(paths)
        if list(svc._session().out.rglob("001.pdf")):
            component.write_bytes(b"replaced during export")

    monkeypatch.setattr(adapter, "unload_generated", replace)
    with pytest.raises(CadError, match="input Stage changed") as error:
        build_checked(svc, request)
    assert error.value.code == CHECKS_NOT_PASSED and error.value.details["rolled_back"]
    assert error.value.details["failed"]["expectation"]["mismatch"] == ["pdf_pages"]
    assert component.read_bytes() == b"first component"


def test_inconsistent_dependency_list_cannot_establish_a_fix(svc, monkeypatch):
    begin(svc)
    svc.build(PartSpec.model_validate(steps()[0]["spec"]))
    request = _failed_print(svc, monkeypatch, "Base")
    session = svc._session()
    record = session.history()[-1]
    record["result"]["report"]["steps"][0]["depends_on"] = ["AnotherModel"]
    session.log(record["op"], record["args"], record["result"])
    result = review_build_retries(svc, request.change_id)
    assert result["status"] == "design_changed"
    assert "AnotherModel" not in json.dumps(result)

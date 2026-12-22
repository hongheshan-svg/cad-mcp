import json
from pathlib import Path

import pytest

from cadmcp.detailing import asm_notes
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.learn.step_plate import draft_plate
from test_step_shoulders import sample


def plate(tmp_path):
    path = tmp_path / "Plate.stp"
    path.write_bytes(sample(plate=True))
    return PartSpec.model_validate(draft_plate(path, name="Plate", material="Q235")["part"])


def test_source_trace(svc, tmp_path):
    svc.change_begin("ReviewTrace")
    spec = plate(tmp_path)
    spec.properties.update(CADMCP_REVIEW="hold", CADMCP_PDF_SHA256="a" * 64, CADMCP_NOTE_2="<孔径冲突>")
    svc.build(spec)
    for name, ref, count, step in [("Sub", "part:Plate", 2, [80, 0, 0]), ("Top", "asm:Sub", 3, [0, 90, 0])]:
        svc.build(AssemblySpec(name=name, part_no=name, title=name, components=[
            dict(id="item", source=ref, array=dict(count=count, step=step))]))
    for model in ("Plate", "Top"):
        svc.build(DrawingSpec(model=model))
    top = svc._models()["Top"].resolved
    assert top.instances[0].source.properties["CADMCP_REVIEW"] == "hold"
    assert "禁止投产" in asm_notes(top)[0]
    summary = svc.validate()["source_review"]
    item, = summary["parts"]
    assert item["assemblies"] == {"Sub": 2, "Top": 6}
    assert sorted(item["drawings"]) == ["Plate_DRW", "Top_DRW"]
    assert item["pdf_sha256"] == "a" * 64
    assert summary["status"] == "hold" and not summary["production_release"]
    result = svc.prepare_review(assemblies=[])
    assert result["source_review"] == summary
    html = Path(result["report"]).read_text("utf8")
    assert "&lt;孔径冲突&gt;" in html and "<孔径冲突>" not in html and "Top × 6" in html
    svc.policy.commit_requires.append("source_reviews_clear")
    with pytest.raises(CadError, match="source review"):
        svc.commit("A")


def test_source_archive(svc, tmp_path):
    svc.change_begin("ReviewArchive")
    svc.build(plate(tmp_path))
    result = svc.commit("A")
    assert result["source_review"]["status"] == "review_only"
    report = json.loads((Path(result["release"]) / "change_report.json").read_text("utf8"))
    assert report["source_review"] == result["source_review"]

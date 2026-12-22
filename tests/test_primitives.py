"""跨 CAD 统一原语：文档模型、统一参数表、按名改参、装配结构、导出；适配器契约。"""
from pathlib import Path

import pytest
from legacy import write_legacy

from cadmcp.errors import CadError
from cadmcp.primitives import contract_violations, edits_for, parameters, structure

INFO = {"kind": "part",
        "dimensions": [{"name": "D1@Boss", "value": 10, "unit": "mm", "feature": "Boss"},
                       {"name": "D3@Sketch2", "value": 80, "unit": "mm"},
                       {"name": "RD1@Drawing", "value": 5, "unit": "mm", "driven": True}],
        "variables": [{"name": "pitch", "value": 80}],
        "equations": [{"lhs": "D3@Sketch2", "rhs": '"pitch"'}],
        "properties": [{"name": "PartNo", "value": "A-1"}]}


def test_contract_violations():
    assert contract_violations(INFO) == []
    assert contract_violations({"kind": "?"})
    assert contract_violations({"kind": "part", "properties": {}})  # 属性必须是列表
    assert contract_violations({"kind": "part", "dimensions": [{"name": "x", "value": "abc"}]})
    assert "名称重复" in contract_violations({"kind": "part", "variables": [{"name": "L", "value": 1},
                                                                         {"name": "l", "value": 2}]})[0]
    assert contract_violations({"kind": "part", "bbox_mm": [1, 2]})
    assert contract_violations([])


def test_parameters_and_edits_for():
    table = {p.name: p for p in parameters(INFO)}
    assert table["pitch"].kind == "variable" and table["D1@Boss"].editable
    assert not table["D3@Sketch2"].editable and "pitch" in table["D3@Sketch2"].reason
    assert not table["RD1@Drawing"].editable and table["PartNo"].kind == "property"
    edits, errors = edits_for(INFO, {"PITCH": 90, "d1@boss": "12", "PartNo": "A-2"})
    assert errors == [] and edits == [{"op": "set_variable", "name": "pitch", "value": 90.0},
                                      {"op": "set_dimension", "name": "D1@Boss", "value": 12.0},
                                      {"op": "set_property", "name": "PartNo", "value": "A-2"}]
    _, errors = edits_for(INFO, {"D3@Sketch2": 1, "nope": 1, "D1@Boss": "abc"})
    assert len(errors) == 3 and "方程式" in errors[0]


def test_structure_merges_instances():
    rows = structure({"kind": "assembly", "components": [
        {"instance": "B-1", "file": "b.prt"}, {"instance": "B-2", "file": "b.prt"},
        {"instance": "B-3", "file": "b.prt", "suppressed": True}, {"instance": "C-1", "file": "c.prt"}]})
    assert [(r["file"], r["count"], r["suppressed"]) for r in rows] == [("b.prt", 2, 1), ("c.prt", 1, 0)]


@pytest.fixture
def legacy(svc, tmp_path):
    src = write_legacy(tmp_path / "designs" / "OLD")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    svc.change_begin("OLD", sources=[str(src)])
    return svc


def test_export_preserves_dotted_numbers_and_strips_only_cad_iteration(legacy, monkeypatch):
    from cadmcp.adapters.creo.files import document_version

    workspace = legacy._session()
    adapter = legacy._target(workspace.target_id).adapter

    def export(path, fmt, out):
        out.parent.mkdir(exist_ok=True)
        out.write_bytes(path.read_bytes())
        return out

    monkeypatch.setattr(adapter, "export", export)
    outputs = []
    for number in ("DEMO.PIPE.0007A", "DEMO.PIPE.0008A"):
        src = workspace.work / (number + ".SLDPRT")
        src.write_text(number, encoding="utf-8")
        outputs.append(Path(legacy.doc_export(src.name, "step")["file"]))
    assert [f.name for f in outputs] == ["DEMO.PIPE.0007A.step", "DEMO.PIPE.0008A.step"]
    assert all(f.read_text(encoding="utf-8") == f.stem for f in outputs)
    monkeypatch.setattr(adapter, "document_version", document_version)
    src = workspace.work / "Plate.03.prt.17"
    src.write_text("iteration 17", encoding="utf-8")
    assert Path(legacy.doc_export(src.name, "step")["file"]).name == "Plate.03.step"


def test_doc_read_set_structure_export(legacy):
    svc = legacy
    r = svc.doc_read("Bracket.mprt")
    assert r["document"]["kind"] == "part" and r["used_by"] == ["Bracket.mdrw", "Station.masm"]
    params = {p["name"]: p for p in r["parameters"]}
    assert params["pitch"]["kind"] == "variable" and params["D3@Sketch2"]["editable"] is False
    assert params["PartNo"]["value"] == "OLD-001"

    with pytest.raises(CadError) as e:
        svc.doc_set("Bracket.mprt", {"D3@Sketch2": 90})
    assert "方程式" in e.value.message
    with pytest.raises(CadError) as e:
        svc.doc_set("Bracket.mprt", {"nope": 1})
    assert e.value.code == "PARAM_NOT_FOUND"
    r = svc.doc_set("Bracket.mprt", {"pitch": 90, "D1@Boss-Extrude1": 12})
    assert r["applied"] and {"name": "D3@Sketch2", "before": 80, "after": 90.0} in r["diff"]["dimensions"]
    assert [e["op"] for e in r["edits"]] == ["set_variable", "set_dimension"]

    s = svc.doc_structure("Station.masm")
    assert s["unique_parts"] == 2 and s["total"] == 2
    with pytest.raises(CadError):
        svc.doc_structure("Bracket.mprt")
    out = svc.doc_export("Bracket.mprt", "json")  # mock 只能导 json/svg；真 CAD 导 step/pdf/dxf
    assert out["ok"] and out["file"].endswith("Bracket.json")
    with pytest.raises(CadError) as e:
        svc.doc_export("Bracket.mprt", "step")
    assert e.value.code == "CAPABILITY_UNSUPPORTED"


def test_inspect_contract_fixture_wraps_adapters():
    from cadmcp.adapters.mock import MockAdapter

    assert MockAdapter.inspect.__name__ == "checked"  # conftest 的契约门禁已套上

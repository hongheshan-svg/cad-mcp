"""“图纸信息”设置：保存/读取、套用规则、出图效果和界面。"""
import os

import pytest

from cadmcp.drawing_info import DrawingInfo, example
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec

PLATE = dict(kind="part", name="Plate", part_no="P-1", title="板", material="Q235", surface_treatment="发黑", base=dict(
    type="extrude", profile=dict(shape="rect", width=80, height=50), thickness=8))


def drawing(**kw):
    return DrawingSpec(model="Plate", **kw).for_ai()


def test_roundtrip_and_missing_file(tmp_path):
    path = tmp_path / "x" / "drawing-info.json"
    assert DrawingInfo.load(path) == DrawingInfo()
    info = DrawingInfo(company="示例公司", notes=["去除油污。"], title_fields={"客户": "甲"}, show_mass=False)
    info.save(path)
    assert DrawingInfo.load(path) == info


@pytest.mark.parametrize("text", ["{", "[]", '{"notes": "x"}', '{"notes": [1]}', '{"surface_finish": "Ra 7"}',
                                  '{"title_fields": {"审核": "张三"}}'])
def test_bad_file_stops_drawing(tmp_path, text):
    path = tmp_path / "drawing-info.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CadError):
        DrawingInfo.load(path)


@pytest.mark.parametrize("key", ["设计人", "审核", "批准", "Checker", "图号", "Material"])
def test_signatures_and_model_fields_cannot_be_preset(tmp_path, key):
    with pytest.raises(CadError):
        DrawingInfo(title_fields={key: "张三"}).save(tmp_path / "a.json")
    assert not (tmp_path / "a.json").exists()


def test_defaults_change_nothing():
    spec = drawing()
    assert DrawingInfo().apply(spec) == (spec, {})


def test_spec_values_win_but_hidden_items_stay_hidden():
    info = DrawingInfo(general_tolerance="GB/T 1804-c", surface_finish="Ra 6.3", show_bom=False, show_mass=False)
    spec, _ = info.apply(drawing())
    assert (spec.general_tolerance, spec.surface_finish, spec.bom_table) == ("GB/T 1804-c", "Ra 6.3", False)
    spec, _ = info.apply(drawing(general_tolerance="GB/T 1804-f", surface_finish="Ra 1.6", bom_table=True,
                                 title_block={"mass": "1 kg"}))
    assert (spec.general_tolerance, spec.surface_finish, spec.bom_table) == ("GB/T 1804-f", "Ra 1.6", False)
    assert spec.title_block["mass"] == "" and spec.title_block["designer"] == "AI"


def test_applying_twice_is_stable():
    info = DrawingInfo(company="示例公司", notes=["去除油污。"], show_balloons=False)
    once, _ = info.apply(drawing(notes=["孔口倒角。"]))
    assert once.notes == ["孔口倒角。", "去除油污。"] and info.apply(once) == (once, {})


@pytest.fixture
def svc(tmp_path):
    s = CadService.from_config(None, workspace_root=str(tmp_path / "ws"))
    s.drawing_info_file = tmp_path / "drawing-info.json"
    s.change_begin("info")
    s.build(PartSpec.model_validate(PLATE))
    return s


def built(svc, model="Plate"):
    result = svc.build(DrawingSpec(model=model).for_ai())
    return result, svc._models()[result["name"]].resolved


def test_part_drawing_follows_saved_settings_without_restart(svc):
    _, before = built(svc)
    assert before.title_block["mass"] and before.title_block["surface_treatment"] == "发黑"
    DrawingInfo(company="示例公司", notes=["去除油污。"], title_fields={"客户": "甲"}, general_tolerance="GB/T 1804-c",
                show_mass=False, show_surface_treatment=False, show_fit_deviations=False).save(svc.drawing_info_file)
    result, plan = built(svc)
    tb = plan.title_block
    assert (tb["Company"], tb["客户"], tb["mass"], tb["surface_treatment"], tb["designer"]) == ("示例公司", "甲", "", "", "AI")
    text = "\n".join(plan.notes)
    assert "去除油污" in text and "GB/T 1804-c" in text and "表面处理：发黑" in text
    assert "drawing_info" in result["learned_defaults"]
    assert not [f for f in result["rules"]["findings"] if f["severity"] == "error"]


def test_assembly_without_bom_and_balloons(svc):
    svc.build(AssemblySpec.model_validate(dict(name="Asm", part_no="A-1", title="总装", components=[
        dict(id="a", source="part:Plate"), dict(id="b", source="part:Plate", place=dict(offset=[0, 0, 8]))])))
    _, plan = built(svc, "Asm")
    assert plan.bom and plan.balloons
    DrawingInfo(show_bom=False, show_balloons=False).save(svc.drawing_info_file)
    _, plan = built(svc, "Asm")
    assert not plan.bom and not plan.balloons


def test_project_name_fills_only_when_missing(svc):
    DrawingInfo(project_name="示例产线").save(svc.drawing_info_file)
    assert built(svc)[1].title_block["Project"] == "示例产线"
    spec, _ = DrawingInfo(project_name="示例产线").apply(drawing(title_block={"Project": "另一条线"}))
    assert spec.title_block["Project"] == "另一条线"


@pytest.mark.parametrize("bad", [dict(part_no_format="ABC"), dict(part_no_format="A/##"), dict(file_naming="{名称}")])
def test_bad_naming_rules_are_not_saved(tmp_path, bad):
    with pytest.raises(CadError):
        DrawingInfo(**bad).save(tmp_path / "a.json")


def test_example():
    assert example(DrawingInfo()) == ""
    assert example(DrawingInfo(part_no_format="J9901-##-###", file_naming="{图号}_{名称}")) == "J9901-01-001_安装板"
    assert example(DrawingInfo(part_no_format="@#")) == "A1"


def test_new_models_must_follow_naming(svc):
    DrawingInfo(part_no_format="J1-###，J1-A##", file_naming="{图号}_{名称}").save(svc.drawing_info_file)
    svc.build(PartSpec.model_validate(PLATE))  # 设规则前已有的照旧可改
    new = {**PLATE, "name": "X"}
    with pytest.raises(CadError, match="图号格式"):
        svc.build(PartSpec.model_validate(new))
    new["part_no"] = "J1-007"
    with pytest.raises(CadError) as exc:
        svc.build(PartSpec.model_validate(new))
    assert exc.value.details["name"] == "J1-007_板" and "X" not in svc._models()
    assert svc.build(PartSpec.model_validate({**new, "name": "J1-007_板"}))["ok"]
    svc.build(PartSpec.model_validate({**new, "name": "Bolt", "part_no": "GB70", "category": "standard"}))
    asm = dict(kind="assembly", name="Asm", part_no="J1-A01", title="总装", components=[dict(id="a", source="part:J1-007_板")])
    with pytest.raises(CadError, match="文件名"):
        svc.build(AssemblySpec.model_validate(asm))
    assert svc.build(AssemblySpec.model_validate({**asm, "name": "J1-A01_总装"}))["ok"]


def test_naming_details():
    info = DrawingInfo(part_no_format="P#", file_naming="{图号}_{名称}")
    assert info.file_name("P1", "板 A/B") == "P1_板 A-B"
    part = PartSpec.model_validate({**PLATE, "part_no": "P1"})
    info.check_naming(part, ascii_only=True)  # Creo 文件名不能用中文
    with pytest.raises(CadError):
        info.check_naming(part)
    with pytest.raises(CadError):
        info.check_naming(PartSpec.model_validate({**PLATE, "part_no": "P１"}))


def test_change_begin_tells_the_rules(svc, monkeypatch):
    from cadmcp.gateway import server

    monkeypatch.setattr(server, "svc", lambda: svc)
    assert "naming" not in server.cad_change_begin("a")
    DrawingInfo(project_name="线", part_no_format="P-##").save(svc.drawing_info_file)
    assert server.cad_change_begin("b")["naming"]["part_no_format"].startswith("P-##")


def test_page_saves_and_rejects(tmp_path):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from cadmcp.desktop.ui import DrawingInfoPage

    app = QApplication.instance() or QApplication([])
    path = tmp_path / "drawing-info.json"
    page = DrawingInfoPage(path)
    assert page.read() == DrawingInfo()
    page.company.setText("示例公司")
    page.checks["show_mass"].setChecked(False)
    page.notes.setPlainText("去除油污。\n\n")
    page.fields.setPlainText("客户＝甲")
    page.b_save.click()
    saved = DrawingInfo(company="示例公司", notes=["去除油污。"], title_fields={"客户": "甲"}, show_mass=False)
    assert DrawingInfo.load(path) == saved and "已保存" in page.status.text()
    page.fields.setPlainText("审核=张三")
    page.b_save.click()
    assert "没有保存" in page.status.text() and DrawingInfo.load(path) == saved
    assert DrawingInfoPage(path).read() == saved
    app.processEvents()

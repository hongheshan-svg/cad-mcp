"""“图纸信息”设置：保存/读取、套用规则、出图效果和界面。"""
import os

import pytest

from cadmcp.drawing_info import DrawingInfo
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

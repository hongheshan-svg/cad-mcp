"""Creo 出图：假 creopyson 上跑 DrawingPlan 编译与执行（真实行为见 docs/WINDOWS_TEST.md）。"""
import sys
from types import SimpleNamespace

import pytest
from fake_creopyson import install_fake_creopyson, native_fixture
from test_core import PLATE_PRECISION

from cadmcp.adapters.creo.adapter import CreoAdapter
from cadmcp.adapters.creo.drawing import compile_drawing
from cadmcp.adapters.creo.toolkit import ToolkitError
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part

TEMPLATES = {f"drawing_{s}": f"{s.lower()}.drw" for s in ("A4", "A3", "A2", "A1", "A0")}


@pytest.fixture
def creo():
    saved = sys.modules.get("creopyson")
    fake = install_fake_creopyson()
    yield fake
    if saved is None:
        sys.modules.pop("creopyson", None)
    else:
        sys.modules["creopyson"] = saved


def _plan():
    r = resolve_part(PartSpec.model_validate(PLATE_PRECISION))
    plan = plan_part_drawing(DrawingSpec(model=r.name, title_block={"designer": "AI"}), r)
    plan.name = r.name + "_DRW"
    return plan


def _adapter():
    return CreoAdapter("10.0", templates=TEMPLATES)


def names(fake):
    return [c[0] for c in fake.calls]


def test_views_scale_pdf(creo, tmp_path):
    plan = _plan()
    br = _adapter().build_drawing(plan, native_fixture(tmp_path / "plate.prt.9"), tmp_path, None)
    calls: dict[str, list] = {}
    for n, kw in creo.calls:
        calls.setdefault(n, []).append(kw)
    dc = calls["drawing_create"][0]  # 图纸：模板按图幅、比例 = plan.scale
    assert dc["template"] == TEMPLATES[f"drawing_{plan.sheet}"] and dc["scale"] == plan.scale
    assert dc["model"] == "plate.prt"
    assert calls["file_open"][0]["file_"] == "plate.prt.9"
    gen = calls["drawing_create_gen_view"]  # 主视图一般视图，其余为投影视图
    assert gen[0]["model_view"] == "FRONT" and gen[0]["view"] == "V_FRONT"
    proj = calls.get("drawing_create_proj_view", [])
    assert all(p["parent_view"] == "V_FRONT" for p in proj) and proj
    assert len(gen) + len(proj) == len([v for v in plan.views if v.type != "section"])
    front = next(v for v in plan.views if v.type == "front")  # mm 原样写入图纸坐标
    assert gen[0]["point"] == {"x": round(front.origin_on_sheet[0], 4), "y": round(front.origin_on_sheet[1], 4), "z": 0.0}
    for projected in proj:
        view = next(v for v in plan.views if projected["view"] == f"V_{v.type.upper()}")
        point = projected["point"]
        axis, fixed_axis = ("y", "x") if view.type in ("top", "bottom") else ("x", "y")
        index = "xy".index(axis)
        assert point[fixed_axis] == point["z"] == 0.0
        assert point[axis] == round(view.origin_on_sheet[index] - front.origin_on_sheet[index], 4)
    for g in gen:
        if g["view"] == "V_ISO":
            assert g["scale"] == plan.scale * 0.5 and g["model_view"] == "TRIMETRIC"
    assert names(creo).index("drawing_create") < names(creo).index("parameter_set")
    assert {kw["file_"] for kw in calls["parameter_set"]} == {f"{plan.name}.drw"}
    ps = {kw["name"]: kw["value"] for kw in calls["parameter_set"]}
    assert ps["CADMCP_PART_NO"] == plan.title_block["part_no"] and ps["CADMCP_MATERIAL"] == plan.title_block["material"]
    assert calls["file_save"][0]["file_"] == f"{plan.name}.drw"
    pdf = calls["interface_export_pdf"][0]
    assert pdf["filename"] == f"{plan.name}.pdf" and pdf["dirname"] == str(tmp_path)
    # 回读只放真正读到的视图名
    assert br.extra["rendered"] == {"views": creo.views}
    assert br.path.name == f"{plan.name}.drw.1" and br.path.is_file()
    assert (tmp_path / f"{plan.name}.oplog.json").exists()
    assert not [f for f in check_drawing(plan, br.extra["rendered"]) if f["rule"] in ("D004", "D005")]


def test_without_extension_warns(creo, tmp_path):
    creo.fail.add("ext")
    br = _adapter().build_drawing(_plan(), native_fixture(tmp_path / "plate.prt"), tmp_path, None)
    w = "\n".join(br.regen["warnings"])
    assert br.regen["status"] == "warnings"
    assert "cadmcp_show_dims" in w and "ext.cadmcp_note" in w and "尺寸" in w
    assert any(n.startswith("ext:") for n in names(creo))  # 确实尝试过扩展
    assert "interface_export_pdf" in names(creo)  # 扩展缺失不影响保存/导出


def test_creo_missing_projected_view_is_reported_after_regeneration(creo, tmp_path, monkeypatch):
    monkeypatch.setattr(creo, "drawing_list_views", lambda **_: ["v_front", {"name": "V_ISO"}])
    plan = _plan()
    drawing = _adapter().build_drawing(plan, native_fixture(tmp_path / "plate.prt"), tmp_path, None)
    assert drawing.path.is_file()
    assert {"op": "creoson.drawing_list_views", "view": "V_TOP",
            "error": "Creo 再生后未回读到要求的视图"} in drawing.extra["rendered"]["operation_failures"]
    errors = [f["native_operation"] for f in check_drawing(plan, drawing.extra["rendered"]) if f["rule"] == "D024"]
    assert {e["view"] for e in errors} == {"V_TOP"}


def test_creo_rejected_native_tolerance_is_a_drawing_error(creo, tmp_path):
    plan = _plan()
    plan.dims = [d for d in plan.dims if d.ref == "overall_x"]
    dimension = next(d for d in plan.dims if d.ref == "overall_x")
    dimension.text = f"{dimension.value:g}(+0.05/-0.05)"
    adapter = _adapter()

    def call(command, **args):
        if command == "drw.projection":
            return {"projection": args["projection"]}
        if command == "drw.dim" and args.get("tol") == [0.05, -0.05]:
            return {"id": 17, "tol_set": False}
        return {}

    adapter.tk = SimpleNamespace(call=call)
    drawing = adapter.build_drawing(plan, native_fixture(tmp_path / "plate.prt"), tmp_path, None)
    errors = [f["native_operation"] for f in check_drawing(plan, drawing.extra["rendered"]) if f["rule"] == "D024"]
    assert errors == [{"op": "tk.drw.dim", "view": "V_FRONT", "ref": "overall_x",
                       "error": "RuntimeError: Creo 未能设置计划要求的尺寸公差"}]


def test_drawing_create_failure_is_error(creo, tmp_path):
    creo.fail.add("drawing_create")
    with pytest.raises(CadError) as e:
        _adapter().build_drawing(_plan(), native_fixture(tmp_path / "plate.prt"), tmp_path, None)
    assert e.value.code == "NATIVE_ERROR"
    assert "file_save" not in names(creo)


def test_title_parameter_write_failure_discards_unsaved_drawing(creo, tmp_path):
    plan = _plan()
    model = native_fixture(tmp_path / "plate.prt.1")
    creo.fail.add("parameter_set")
    with pytest.raises(CadError, match="parameter_set"):
        _adapter().build_drawing(plan, model, tmp_path, None)
    assert "file_save" not in names(creo)
    assert creo.resident == {"plate.prt": model}
    creo.fail.remove("parameter_set")
    assert _adapter().build_drawing(plan, model, tmp_path, None).path.is_file()


def test_missing_sheet_template_warns_in_plan():
    ops = compile_drawing(_plan(), "plate.prt", {})
    assert any(o.op == "warn" and "模板" in o.args["message"] for o in ops)


def test_export_uses_exact_iteration_and_preserves_previous_result_on_failure(creo, tmp_path):
    adapter = _adapter()
    earlier = native_fixture(tmp_path / "plate.prt.9")
    current = native_fixture(tmp_path / "plate.prt.10")
    outside = tmp_path / "other"
    outside.mkdir()
    wrong_directory = native_fixture(outside / current.name)
    assert adapter.open(current, readonly=True)["name"] == "plate.prt"
    out = tmp_path / "exports" / "plate.step"
    assert adapter.export(current, "step", out) == out
    original = out.read_bytes()
    assert original.startswith(b"ISO-10303-21;")
    assert [kw["file_"] for method, kw in creo.calls if method == "interface_export_file"] == ["plate.prt"]
    drawing = native_fixture(tmp_path / "plate.drw.1")
    pdf = adapter.export(drawing, "pdf", tmp_path / "plate.pdf")
    assert pdf.read_bytes().startswith(b"%PDF-")
    for wrong_model in (earlier, wrong_directory):
        with pytest.raises(CadError, match="session document does not match"):
            adapter.export(wrong_model, "step", out)
    creo.skip_export = True
    with pytest.raises(CadError, match="did not create a valid step export"):
        adapter.export(current, "step", out)
    assert out.read_bytes() == original
    assert list(out.parent.iterdir()) == [out]


def test_published_creo_pdf_rejects_an_older_resident_child_iteration(creo, tmp_path):
    adapter = _adapter()
    release = tmp_path / "release"
    release.mkdir()
    drawing = native_fixture(release / "fixture.drw.2")
    assembly = native_fixture(release / "fixture.asm.4")
    current = native_fixture(release / "plate.prt.10")
    earlier = native_fixture(release / "plate.prt.9")
    creo.dependencies = {"fixture.drw": {"fixture.asm"}, "fixture.asm": {"plate.prt"}}
    creo.creo_cd(str(tmp_path))
    creo.resident["plate.prt"] = earlier
    refs = {drawing: {assembly}, assembly: {current}, current: set()}
    out = tmp_path / "fixture.pdf"
    with pytest.raises(CadError, match="published references") as failure:
        adapter.export_published(drawing, "pdf", out, release, refs)
    assert earlier.name in failure.value.hint
    assert not out.exists() and "interface_export_pdf" not in names(creo)
    assert creo.resident == {"plate.prt": earlier} and creo.cwd == tmp_path

    creo.resident["plate.prt"] = current
    with pytest.raises(CadError, match="published files already loaded"):
        adapter.export_published(drawing, "pdf", out, release, refs)
    assert creo.resident == {"plate.prt": current}
    creo.resident.clear()
    assert adapter.export_published(drawing, "pdf", out, release, refs) == out
    assert out.read_bytes().startswith(b"%PDF-")
    assert not creo.resident and creo.cwd == tmp_path


def test_open_rejects_wrong_iteration_returned_by_creo(creo, tmp_path, monkeypatch):
    earlier = native_fixture(tmp_path / "plate.prt.9")
    current = native_fixture(tmp_path / "plate.prt.10")
    open_file = creo.file_open

    def open_earlier(filename, **kwargs):
        open_file(earlier.name, **kwargs)

    monkeypatch.setattr(creo, "file_open", open_earlier)
    with pytest.raises(CadError, match="session document does not match"):
        _adapter().open(current, readonly=True)


def test_native_readback_converts_creo_model_axes_and_units(creo, svc):
    from cadmcp.gateway.service import Target

    svc.targets["creo-native"] = Target("creo-native", _adapter())
    svc.change_begin("readback", target="creo-native")
    path = native_fixture(svc._session().work / "plate.prt.10")
    creo.length_unit = "inch"
    creo.boxes["plate.prt"] = {"xmin": -1.0, "xmax": 2.0, "ymin": 0.0, "ymax": 0.25, "zmin": -0.5, "zmax": 0.5}
    creo.volumes["plate.prt"] = 0.5
    readback = svc.open_existing(str(path), native_readback=True)
    assert readback["readonly"] and readback["source"] == "cad"
    assert readback["bbox_mm"] == pytest.approx([76.2, 25.4, 6.35])
    assert readback["volume_mm3"] == pytest.approx(0.5 * 25.4 ** 3)
    assert readback["feature_names"] == ["Base"]
    creo.length_unit = "unknown"
    with pytest.raises(CadError, match="unknown length unit"):
        svc.open_existing(str(path), native_readback=True)


def test_native_readback_reports_loaded_creo_iteration_and_unresolved_component(creo, tmp_path):
    folder = tmp_path / "release"
    folder.mkdir()
    assembly = native_fixture(folder / "fixture.asm.4")
    native_fixture(folder / "plate.prt.10")
    actual = native_fixture(tmp_path / "plate.prt.8")
    creo.resident["plate.prt"] = actual
    creo.dependencies["fixture.asm"] = {"plate.prt", "pad.prt"}
    creo.boxes["fixture.asm"] = {"xmin": 0, "xmax": 80, "ymin": 0, "ymax": 18, "zmin": -50, "zmax": 0}
    report = _adapter().read_native(assembly)
    assert report["references"] == [str(actual.resolve())]
    assert report["unresolved_references"] == ["pad.prt"]
    drawing = native_fixture(folder / "fixture.drw.2")
    creo.dependencies["fixture.drw"] = {"fixture.asm"}
    creo.views = ["V_FRONT", "V_TOP"]
    report = _adapter().read_native(drawing)
    assert report["references"] == [str(assembly.resolve())]
    assert report["view_count"] == 2
    assert "dimensions" not in report

    adapter = _adapter()
    annotation_result = {
        "dimensions": [{"name": "add1", "kind": "ordinate", "value_mm": 15, "nominal": True, "associative": True}],
        "note_texts": ["2×Φ7 通"],
    }

    def read_annotations(command, **args):
        if command == "drw.annotation_references":
            raise ToolkitError("UNKNOWN_CMD", "old bridge")
        assert command == "drw.annotations" and args == {"drawing": "fixture"}
        return annotation_result

    adapter.tk = SimpleNamespace(call=read_annotations)
    report = adapter.read_native(drawing)
    assert {key: report[key] for key in annotation_result} == annotation_result
    assert report["annotation_references_checked"] is False
    assert "note_details" not in report  # older Toolkit builds still supply drawing text and dimensions
    annotation_result["note_details"] = [{"text": "2×Φ7 通", "circular_leader_diameters_mm": [7.0]}]
    assert adapter.read_native(drawing)["note_details"] == annotation_result["note_details"]
    del annotation_result["dimensions"]
    with pytest.raises(CadError, match="missing or invalid Toolkit drawing field dimensions"):
        adapter.read_native(drawing)


def test_unit_scale_and_capability(creo):
    plan = _plan()
    ops = compile_drawing(plan, "plate.prt", TEMPLATES, sheet_unit_scale=1 / 25.4)
    gen = next(o for o in ops if o.op == "creoson.drawing_create_gen_view")
    front = next(v for v in plan.views if v.type == "front")
    assert gen.args["point"]["x"] == round(front.origin_on_sheet[0] / 25.4, 4)
    assert _adapter().capabilities()["build_drawing"] == "partial"

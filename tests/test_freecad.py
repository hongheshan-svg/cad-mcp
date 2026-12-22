"""FreeCAD compiler checks and an opt-in test against an installed FreeCAD."""
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import pytest

from cadmcp.adapters.freecad.drawing import compile_drawing
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import inspect_drawing_pdf


@pytest.fixture
def plate():
    return PartSpec.model_validate({
        "name": "Mount", "part_no": "MT-01", "title": "安装板 & 支架",
        "material": "AL6061-T6", "surface_treatment": "阳极氧化", "parameters": {"T": 8},
        "base": {"type": "extrude", "thickness": "T",
                 "profile": {"shape": "rect", "width": 60, "height": 40, "corner_radius": 3}},
    })


@pytest.fixture
def drilled_plate(plate):
    data = plate.model_dump()
    data["base"]["profile"].update(width=120, height=66)
    data["parameters"]["AccessX"] = 10
    data["features"] = [
        {"feature": "hole", "name": "Fastener", "type": "clearance", "size": "M6",
         "pattern": {"kind": "grid", "origin": [-45, -20], "nx": 2, "ny": 2, "dx": 90, "dy": 40}},
        {"feature": "hole", "name": "Access", "type": "simple", "size": 12, "positions": [["AccessX", -8]]},
    ]
    return PartSpec.model_validate(data)


def test_techdraw_compiles_shared_plan(plate):
    model = resolve_part(plate)
    spec = DrawingSpec(model=plate.name, sheet="A3", projection="third_angle",
                       revisions=[{"rev": "A", "description": "首发 & 归档"}])
    plan = plan_part_drawing(spec, model)
    compiled = compile_drawing(plan, model)

    assert compiled["projection"] == "Third angle"
    assert compiled["size"] == (420, 297)
    views = {v["name"]: v for v in compiled["views"]}
    assert views["front"]["direction"] == (0, -1, 0)
    assert views["top"]["direction"] == (0, 0, 1)
    assert views["top"]["origin"][1] > views["front"]["origin"][1]
    assert {d["ref"]: d["value"] for d in compiled["dimensions"]} == {
        "overall_x": 60, "overall_y": 40, "overall_z": 8, "corner_radius": 3,
    }
    page = ET.fromstring(compiled["template"])
    assert page.get("width") == "420mm"
    assert "安装板 & 支架" in list(page.itertext())
    assert "首发 & 归档" in list(page.itertext())


def test_techdraw_rejects_unsupported_part_features(plate):
    data = plate.model_dump()
    data["features"] = [{"feature": "hole", "name": "Pin", "type": "simple", "size": 6,
                         "positions": [[7, 9]], "depth": 3}]
    model = resolve_part(PartSpec.model_validate(data))
    plan = plan_part_drawing(DrawingSpec(model=plate.name), model)
    with pytest.raises(CadError) as caught:
        compile_drawing(plan, model)
    assert caught.value.code == CAPABILITY_UNSUPPORTED


@pytest.fixture
def native_service(tmp_path):
    config = os.environ.get("CADMCP_FREECAD_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_FREECAD_TEST_CONFIG to run against an installed FreeCAD")
    service = CadService.from_config(config, workspace_root=str(tmp_path / "workspaces"))
    target = next((item for item in service.list_targets()["targets"] if item["cad"] == "freecad"), None)
    assert target is not None, service.list_targets()
    service.change_begin("native-test", target=target["id"])
    return service


def test_native_freecad_publish_and_reopen(plate, native_service):
    service = native_service
    part = service.build(plate)
    assert part["measured"]["bbox_mm"] == pytest.approx([60, 40, 8])
    assert part["measured"]["source"] == "freecad"
    part_path = Path(part["file"])
    assert part_path.suffix == ".FCStd"
    assert {feature["type"] for feature in service.open_existing(part["file"])["features"]} >= {
        "PartDesign::Pad", "Sketcher::SketchObject",
    }

    drawing = service.build(DrawingSpec(model=plate.name, title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["passed"]
    drawing_path = Path(drawing["file"])
    assert drawing_path.suffix == ".FCStd"
    assert {d["ref"]: d["value_mm"] for d in service.open_existing(str(drawing_path))["dimensions"]} == {
        "overall_x": 60, "overall_y": 40, "overall_z": 8, "corner_radius": 3,
    }
    updated = service.set_parameters(plate.name, {"T": 12})
    assert updated["rebuilt_dependents"] == [drawing["name"]]
    step = Path(service.export(plate.name, "step")["file"])
    assert step.read_text(encoding="ascii").startswith("ISO-10303-21;")

    release = service.commit("A", description="首发 & 归档", by="CADMCP")
    assert all(release["gates"].values())
    final = service.open_existing(str(Path(release["release"]) / drawing_path.name))
    assert final["regen"]["status"] == "ok"
    assert {d["ref"]: d["value_mm"] for d in final["dimensions"]} == {
        "overall_x": 60, "overall_y": 40, "overall_z": 12, "corner_radius": 3,
    }
    assert {"front", "top", "iso"} <= set(final["views"])
    assert final["title_block"]["name"] == plate.title
    assert final["title_block"]["revision"] == "A"
    assert final["revision_rows"] == 1
    assert any("阳极氧化" in note for note in final["notes"])


def test_techdraw_compiles_native_hole_dimensions(drilled_plate):
    model = resolve_part(drilled_plate)
    plan = plan_part_drawing(DrawingSpec(model=model.name, sheet="A3"), model)
    compiled = compile_drawing(plan, model)
    dims = {d["ref"]: d for d in compiled["dimensions"]}
    assert dims["Fastener"]["format"] == "4×⌀%.6w 通"
    assert dims["Access"]["value"] == 12
    assert [dims[f"ord:top.x={x}"]["baseline_ref"] for x in (15, 70, 105)] == ["ord:top.x=0"] * 3
    horizontal = [dims[f"ord:top.x={x}"]["position"][1] for x in (15, 70, 105)]
    assert horizontal[0] > horizontal[1] > horizontal[2]
    top = next(v for v in compiled["views"] if v["name"] == "top")
    assert len(top["holes"]) == 5
    assert len(top["centerlines"]) == 4


def test_native_freecad_drawing_of_drilled_plate(drilled_plate, native_service):
    service = native_service
    service.build(drilled_plate)
    drawing = service.build(DrawingSpec(model=drilled_plate.name, sheet="A3", title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["passed"]
    native = service.open_existing(drawing["file"])
    dims = {d["ref"]: d["value_mm"] for d in native["dimensions"]}
    assert dims == pytest.approx({
        "overall_x": 120, "overall_y": 66, "overall_z": 8, "corner_radius": 3,
        "Fastener": 6.6, "Access": 12, "ord:top.x=15": 15, "ord:top.x=70": 70,
        "ord:top.x=105": 105, "ord:top.y=13": 13, "ord:top.y=25": 25, "ord:top.y=53": 53,
    })
    assert native["baseline_refs"] == ["ord:top.x=0", "ord:top.y=0"]
    assert native["view_geometry"]["top"]["centerlines"] == 4
    assert native["view_geometry"]["front"]["hidden_edges"] > 0

    updated = service.set_parameters(drilled_plate.name, {"AccessX": 4})
    assert updated["rebuilt_dependents"] == [drawing["name"]]
    release = service.commit("A", by="CADMCP")
    assert all(release["gates"].values())
    reopened = service.open_existing(str(Path(release["release"]) / Path(drawing["file"]).name))
    dims = {d["ref"]: d["value_mm"] for d in reopened["dimensions"]}
    assert dims["ord:top.x=64"] == pytest.approx(64)
    assert "ord:top.x=70" not in dims
    assert reopened["view_geometry"]["top"]["centerlines"] == 4


def test_native_freecad_pitch_on_mirrored_bottom_view(drilled_plate, native_service):
    data = drilled_plate.model_dump()
    data["features"] = [{"feature": "hole", "name": "Row", "type": "clearance", "size": "M6", "face": "bottom",
                         "positions": [[-33, -3], [-3, -3], [27, -3]]}]
    service = native_service
    service.build(PartSpec.model_validate(data))
    drawing = service.build(DrawingSpec(model=drilled_plate.name, sheet="A3", projection="third_angle",
                                       views=[{"type": "front"}, {"type": "bottom"}, {"type": "top"}],
                                       title_block={"designer": "CADMCP"}))
    native = service.open_existing(drawing["file"])
    dims = {d["ref"]: d for d in native["dimensions"]}
    assert drawing["rules"]["passed"]
    assert dims["Row"]["value_mm"] == pytest.approx(6.6)
    assert dims["Row.pitch"]["pitch_mm"] == pytest.approx(30)
    assert dims["Row.pitch"]["value_mm"] == pytest.approx(60)
    assert dims["ord:bottom.-x=33"]["value_mm"] == pytest.approx(33)
    assert dims["ord:bottom.y=30"]["value_mm"] == pytest.approx(30)
    assert native["view_geometry"]["bottom"]["centerlines"] == 1


def test_native_freecad_assembly_install_dimensions(drilled_plate, native_service):
    service = native_service
    drilled_plate.parameters["FastenerPitch"] = 90.0
    drilled_plate.features[0].pattern.dx = "FastenerPitch"
    service.build(drilled_plate)
    service.build(AssemblySpec.model_validate({
        "name": "Base", "part_no": "BASE-01", "title": "安装底座",
        "components": [{"id": "mount", "source": f"part:{drilled_plate.name}"}],
    }))
    drawing = service.build(DrawingSpec(model="Base", title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["passed"]
    native = service.open_existing(drawing["file"])
    assert {d["ref"]: d["value_mm"] for d in native["dimensions"] if d["ref"].startswith("install_")} == pytest.approx(
        {"install_x": 90, "install_y": 40})
    edit = service.set_parameters(drilled_plate.name, {"FastenerPitch": 86})
    assert edit["rebuilt_dependents"] == ["Base", "Base_DRW"]
    rebuilt = service.open_existing(drawing["file"])
    assert next(d["value_mm"] for d in rebuilt["dimensions"] if d["ref"] == "install_x") == pytest.approx(86)


def test_native_freecad_linked_assembly_and_exact_interference(plate, native_service, tmp_path):
    service = native_service
    base_data = plate.model_dump()
    base_data.update(features=[{"feature": "hole", "name": "Seat", "type": "simple",
                                "size": 16, "positions": [[0, 0]]}],
                     references=[{"name": "CS_Seat", "origin": [0, 0, 0], "rotate": [0, 0, 90]}])
    service.build(PartSpec.model_validate(base_data))
    service.build(PartSpec.model_validate({
        "name": "Pin", "part_no": "PIN-01", "title": "定位销", "material": "45#",
        "base": {"type": "extrude", "thickness": 12, "profile": {"shape": "circle", "diameter": 10}},
    }))
    unit = service.build(AssemblySpec.model_validate({
        "name": "SeatUnit", "part_no": "AS-01", "title": "定位组件", "parameters": {"Shift": 0},
        "components": [{"id": "pin", "source": "part:Pin",
                        "place": {"to": "base.CS_Seat", "offset": ["Shift", 0, 0], "rotate": [0, 0, 30]}},
                       {"id": "base", "source": f"part:{plate.name}"}],
    }))
    assert unit["measured"]["bbox_mm"] == pytest.approx([60, 40, 12])
    assert unit["measured"]["mass_kg"] > 0
    assert service.interference("SeatUnit") == {
        "ok": True, "method": "exact", "count": 0, "interferences": [], "placeholder_instances": [],
    }
    assert any(f["rule"] == "A001" for f in unit["rules"]["findings"])  # The AABBs do overlap.

    fixture = service.build(AssemblySpec.model_validate({
        "name": "Fixture", "part_no": "AS-00", "title": "工装总成",
        "parameters": {"FastenerCount": 2},
        "components": [{"id": "unit", "source": "asm:SeatUnit"},
                       {"id": "bolt", "source": "lib:SHCS-M6x20",
                        "place": {"align": "CS_Head", "to": "unit.CS_Origin", "offset": [18, 0, 28]},
                        "array": {"count": "FastenerCount", "step": [-36, 0, 0]}}],
    }))
    assert next(row for row in fixture["bom"] if row["part_no"] == "SHCS-M6x20")["qty"] == 2
    assert service.interference("Fixture")["placeholder_instances"] == ["bolt#1", "bolt#2"]
    drawing = service.build(DrawingSpec(model="Fixture", title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["errors"] == 0
    native_drawing = service.open_existing(drawing["file"])
    assert {d["ref"]: d["value_mm"] for d in native_drawing["dimensions"]} == pytest.approx(
        {"overall_x": 60, "overall_y": 40, "overall_z": 34})
    assert {part_no: qty for _, part_no, qty in native_drawing["bom_rows"]} == {"AS-01": 1, "SHCS-M6x20": 2}
    assert {b["instance"] for b in native_drawing["balloons"]} == {"unit", "bolt#1"}
    assert all(b["item"] in {str(row[0]) for row in native_drawing["bom_rows"]} for b in native_drawing["balloons"])

    checkpoint = service.checkpoint("pin seated")["checkpoint"]
    assert service.set_parameters("Fixture", {"FastenerCount": 1})["rebuilt_dependents"] == ["Fixture_DRW"]
    assert next(qty for _, part_no, qty in service.open_existing(drawing["file"])["bom_rows"]
                if part_no == "SHCS-M6x20") == 1
    changed = service.set_parameters("SeatUnit", {"Shift": 13.5})
    assert changed["rebuilt_dependents"] == ["Fixture", "Fixture_DRW"]
    result = service.interference("Fixture")
    assert result["method"] == "exact_with_placeholders"
    assert result["count"] == 1
    hit = result["interferences"][0]
    assert {hit["a"], hit["b"]} == {"unit/base", "unit/pin"}
    assert hit["volume_mm3"] == pytest.approx(200 * 3.141592653589793)
    assert hit["placeholder"] is False
    service.rollback(checkpoint)
    assert service.interference("Fixture")["count"] == 0

    release = Path(service.commit("A", by="CADMCP")["release"])
    exported = service.export_release(str(release / "Fixture.FCStd"), "step")
    assert exported["revision"] == "A" and exported["source_file"] == str(release / "Fixture.FCStd")
    assert Path(exported["file"]).read_text(encoding="ascii").startswith("ISO-10303-21;")
    relocated = service.policy.workspace_root / "copied_release"
    shutil.copytree(release, relocated)
    reopened = service.open_existing(str(relocated / "Fixture.FCStd"))
    assert reopened["kind"] == "assembly"
    instances = {i["id"]: i for i in reopened["instances"]}
    assert [instances["bolt#1"]["transform"][i][3] for i in range(3)] == pytest.approx([18, 0, 8])
    assert [instances["bolt#2"]["transform"][i][3] for i in range(3)] == pytest.approx([-18, 0, 8])
    assert all(Path(i["source_file"]).parent == relocated for i in instances.values())
    assert all(i["link_type"] == "App::Link" for i in instances.values())
    assert instances["bolt#2"]["parameter_driven"]
    for name, expected in (
        ("Fixture", {"CADMCP_Assembly", "Component", "Component001", "Component002"}),
        ("Mount", {"CADMCP_Body", "Pocket"}),
    ):
        with ZipFile(relocated / f"{name}.FCStd") as archive:
            view = ET.fromstring(archive.read("GuiDocument.xml"))
        displayed = {obj.get("name") for obj in view.findall("./ViewProviderData/ViewProvider")
                     if obj.find('./Properties/Property[@name="Visibility"]/Bool').get("value") == "true"}
        assert displayed == expected
    nested = service.open_existing(str(relocated / "SeatUnit.FCStd"))
    assert all(Path(i["source_file"]).parent == relocated for i in nested["instances"])
    drawing_copy = service.open_existing(str(relocated / "Fixture_DRW.FCStd"))
    assert drawing_copy["source_files"] == [str(relocated / "Fixture.FCStd")]
    assert drawing_copy["bom_rows"] == native_drawing["bom_rows"]
    assert drawing_copy["title_block"]["revision"] == "A" and drawing_copy["revision_rows"] == 1
    target = next(t for t in service.list_targets()["targets"] if t["cad"] == "freecad")
    if service.capabilities(target["id"])["capabilities"]["export.pdf"] != "none":
        pdf = Path(service.export_release(str(release / "Fixture_DRW.FCStd"), "pdf")["file"])
        size = service.get_model("Fixture_DRW")["plan"]["sheet_size"]
        page = inspect_drawing_pdf(pdf, size, tmp_path / "Fixture_DRW.png")
        assert page["size_mm"] == pytest.approx(size, abs=1) and page["body_ink_pixels"] > 12
        svg = Path(service.export("Fixture_DRW", "svg")["file"])
        assert ET.parse(svg).getroot().tag == "{http://www.w3.org/2000/svg}svg"
    (relocated / "Pin.FCStd").rename(relocated / "Pin.saved")
    with pytest.raises(CadError) as missing:
        service.open_existing(str(relocated / "Fixture.FCStd"))
    assert missing.value.code == DOC_NOT_FOUND and "Pin.FCStd" in missing.value.message
    with pytest.raises(CadError) as missing_drawing:
        service.open_existing(str(relocated / "Fixture_DRW.FCStd"))
    assert missing_drawing.value.code == DOC_NOT_FOUND and "Pin.FCStd" in missing_drawing.value.message

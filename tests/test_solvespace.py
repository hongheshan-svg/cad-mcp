from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from cadmcp.adapters.solvespace.native import NativePart, compile_part
from cadmcp.errors import CAPABILITY_UNSUPPORTED, CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


@pytest.fixture
def plate():
    return PartSpec.model_validate({
        "name": "GaugePlate", "part_no": "GP-01", "title": "量规安装板", "material": "AL6061-T6",
        "surface_treatment": "阳极氧化", "parameters": {"Width": 96, "Thickness": 9, "AccessU": 12},
        "base": {"type": "extrude", "thickness": "Thickness",
                 "profile": {"shape": "rect", "width": "Width", "height": 56}},
        "features": [
            {"feature": "hole", "name": "Fastener", "type": "clearance", "size": "M6",
             "pattern": {"kind": "grid", "origin": [-33, -17], "nx": 2, "ny": 2, "dx": 66, "dy": 34}},
            {"feature": "hole", "name": "Access", "face": "bottom", "type": "simple", "size": 14,
             "positions": [["AccessU", -4]]},
        ],
    })


def test_solvespace_compiles_editable_native_constraints(plate):
    native = NativePart(compile_part(resolve_part(plate)))
    assert len(native.groups) == 3
    dims = {d["name"]: d["value"] for d in native.dimensions}
    assert dims["Width"] == 96 and dims["Thickness"] == 9
    assert dims["Hole1.Diameter"] == 6.6 and "Hole1.2.Diameter" not in dims
    assert dims["Hole2.1.Y"] == -4
    changed = NativePart(native.edit_dimensions({"Width": 105, "Hole2.1.Y": 0}))
    result = {d["name"]: d["value"] for d in changed.dimensions}
    assert result["Width"] == 105 and result["Hole2.1.Y"] == 0


def test_solvespace_rejects_unsupported_geometry(plate):
    data = plate.model_dump()
    data["features"][-1].update(type="counterbore", size="M6")
    with pytest.raises(CadError) as exc:
        compile_part(resolve_part(PartSpec.model_validate(data)))
    assert exc.value.code == CAPABILITY_UNSUPPORTED


@pytest.fixture
def native_service(tmp_path):
    config = os.environ.get("CADMCP_SOLVESPACE_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_SOLVESPACE_TEST_CONFIG to run against SolveSpace")
    service = CadService.from_config(config, workspace_root=str(tmp_path / "workspaces"))
    target = next((t for t in service.list_targets()["targets"] if t["cad"] == "solvespace"), None)
    assert target is not None, service.list_targets()
    service.change_begin("solvespace-native", target=target["id"])
    return service


def test_native_solvespace_solve_edit_validate_publish(plate, native_service):
    service = native_service
    result = service.build(plate)
    assert result["rules"]["passed"]
    assert result["measured"]["bbox_mm"] == pytest.approx([96, 56, 9])
    assert result["measured"]["through_hole_count"] == 5
    assert result["measured"]["mesh_volume_mm3"] == pytest.approx(result["measured"]["volume_mm3"], rel=0.003)
    path = Path(result["file"])
    current = service.open_existing(str(path))
    assert current["file_version"] is None and current["readonly"]
    assert current["holes"][-1] == {"center_mm": [12, -4], "diameter_mm": 14}
    drawing = service.build(DrawingSpec(model=plate.name, title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["passed"], drawing
    sheet = Path(drawing["file"])
    assert sheet.suffix == ".svg"
    before_labels = [text.text for text in ET.parse(sheet).getroot().iter("{http://www.w3.org/2000/svg}text")]
    assert "96" in before_labels and "102" not in before_labels
    checkpoint = service.checkpoint("before spec edit")["checkpoint"]
    result = service.set_parameters(plate.name, {"Width": 102, "AccessU": 15})
    assert result["rebuilt_dependents"] == [f"{plate.name}_DRW"]
    assert result["measured"]["bbox_mm"] == pytest.approx([102, 56, 9])
    assert service.open_existing(str(path))["holes"][-1]["center_mm"] == pytest.approx([15, -4])
    updated_labels = [text.text for text in ET.parse(sheet).getroot().iter("{http://www.w3.org/2000/svg}text")]
    assert "102" in updated_labels
    service.rollback(checkpoint)
    assert service.open_existing(str(path))["bbox_mm"] == pytest.approx([96, 56, 9])

    step = Path(service.export(plate.name, "step")["file"])
    assert b"MANIFOLD_SOLID_BREP" in step.read_bytes()
    dxf = Path(service.export(plate.name, "dxf")["file"])
    assert "ENTITIES" in dxf.read_text(encoding="utf-8")
    svg = Path(service.export(plate.name, "svg")["file"])
    assert ET.parse(svg).getroot().tag == "{http://www.w3.org/2000/svg}svg"
    pdf = Path(service.export(plate.name, "pdf")["file"])
    assert pdf.read_bytes().startswith(b"%PDF-")

    release = Path(service.commit("A", by="CADMCP")["release"])
    original = release / path.name
    original_bytes = original.read_bytes()
    published_sheet = release / sheet.name
    assert "首次发布" in published_sheet.read_text(encoding="utf-8")
    published_step = service.export_release(str(original), "step")
    assert published_step["source_file"] == str(original) and published_step["revision"] == "A"
    assert b"MANIFOLD_SOLID_BREP" in Path(published_step["file"]).read_bytes()
    assert service.open_existing(str(original))["bbox_mm"] == pytest.approx([96, 56, 9])
    working = service.change_begin("solvespace-revise", sources=[str(original)])
    copy = Path(working["workspace"]) / "work" / path.name
    edited = service.edit_existing(copy.name, [
        {"op": "set_dimension", "name": "Width", "value": 104},
        {"op": "set_dimension", "name": "Thickness", "value": 11},
        {"op": "set_dimension", "name": "Hole1.Diameter", "value": 7.2},
    ])
    assert edited["applied"], edited
    inspected = service.inspect_existing(copy.name)
    assert inspected["bbox_mm"] == pytest.approx([104, 56, 11])
    assert [hole["diameter_mm"] for hole in inspected["holes"]] == pytest.approx([7.2] * 4 + [14])
    last_good = copy.read_bytes()
    failure = service.edit_existing(copy.name, [{"op": "set_dimension", "name": "Hole2.1.X", "value": 51}])
    assert not failure["applied"] and "crosses the plate edge" in failure["regen"]["errors"][0]
    assert copy.read_bytes() == last_good and original.read_bytes() == original_bytes


def test_native_solvespace_annular_extrusion(native_service):
    service = native_service
    spec = PartSpec.model_validate({
        "name": "Spacer", "part_no": "SP-01", "title": "垫环", "material": "AL6061-T6",
        "base": {"type": "extrude", "thickness": 6,
                 "profile": {"shape": "circle", "diameter": 30, "center": [5, -3]}},
        "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 10, "positions": [[5, -3]]}],
    })
    result = service.build(spec)
    readback = service.open_existing(result["file"])
    assert readback["measured"]["bbox_bounds_mm"] == pytest.approx([-10, 20, -18, 12, 0, 6])
    assert readback["holes"] == [{"center_mm": [5, -3], "diameter_mm": 10}]

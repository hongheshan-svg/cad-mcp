"""Display-only changes before the first save of a newly generated SW part."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cadmcp.adapters.solidworks.executor import SwExecutor


def _executor(tmp_path):
    ex = object.__new__(SwExecutor)
    ex.c = SimpleNamespace(swDefaultTemplatePart=1, swDefaultTemplateAssembly=2, swSaveAsOptions_Silent=1)
    ex.sw = Mock()
    ex.features = {}
    ex.readback = {}
    ex.out_dir = tmp_path
    ex._close_sketch = Mock()
    ex._qi = lambda obj, iface: obj
    ex.op_new_document("part", "part.prtdot")
    model = ex.model
    model.SaveAs3.side_effect = lambda path, *_: Path(path).touch() or 0
    return ex


def _feature(kind, visible=2):
    feature = Mock(Visible=visible)
    feature.GetTypeName2.return_value = kind
    feature.Select2.return_value = True
    return feature


def test_preview_hides_generated_refs_after_use_before_saving(tmp_path):
    ex = _executor(tmp_path)
    model = ex.model
    template = _feature("RefPlane")
    ex._ref_planes = lambda: {"Right Plane": template}
    plane = _feature("RefPlane")
    coord = _feature("CoordSys")
    model.FeatureManager.InsertRefPlane.return_value = plane
    model.FeatureManager.CreateCoordinateSystemUsingNumericalValues.return_value = coord
    ex.op_coordinate_system("CS_Origin", (0, 0, 0), (0, 0, 0))
    ex._make_offset_plane(0, 8, "Tap_DrillPlane")
    model.BlankRefGeom.assert_not_called()
    selected = []
    for feature in (coord, plane):
        feature.Select2.side_effect = lambda append, mark, f=feature: selected.append(f) or True
    model.BlankRefGeom.side_effect = lambda: setattr(selected[-1], "Visible", 1)
    report = ex.op_save_as("Plate", ".SLDPRT")["preview_refs"]
    assert report == dict(hidden=["CS_Origin", "Tap_DrillPlane"], unconfirmed=[])
    assert selected == [coord, plane] and ex.features["Tap_DrillPlane"] is plane
    assert template.Visible == 2
    calls = [call[0] for call in model.method_calls]
    saved = calls.index("SaveAs3")
    assert calls[saved - 3:saved] == ["ClearSelection2", "ViewZoomtofit2", "GraphicsRedraw2"]
    assert calls[saved + 1:] == ["ShowNamedView2", "ViewZoomtofit2", "SaveBMP"]  # 截图在存盘之后，不影响文件
    ex.op_save_as("Copy", ".SLDPRT")
    assert model.BlankRefGeom.call_count == 2


@pytest.mark.parametrize("fault", ["wrong_type", "renamed", "selection", "unsupported", "unchanged", "hidden"])
def test_preview_handles_unconfirmed_or_hidden_references(tmp_path, fault):
    ex = _executor(tmp_path)
    feature = _feature("Cut" if fault == "wrong_type" else "CoordSys", 1 if fault == "hidden" else 2)
    ex.model.FeatureManager.CreateCoordinateSystemUsingNumericalValues.return_value = feature
    ex.op_coordinate_system("Origin", (0, 0, 0), (0, 0, 0))
    if fault == "renamed":
        feature.Name = "Other"
    if fault == "unsupported":
        ex.model.BlankRefGeom.side_effect = RuntimeError("unavailable")
    feature.Select2.return_value = fault != "selection"
    report = ex.op_save_as("Plate", ".SLDPRT")["preview_refs"]
    assert report["unconfirmed"] == ([] if fault == "hidden" else ["Origin"])
    assert ex.model.BlankRefGeom.call_count == int(fault in ("unsupported", "unchanged"))
    if fault in ("wrong_type", "renamed", "hidden"):
        feature.Select2.assert_not_called()
    ex.model.ClearSelection2.assert_called_with(True)


def test_redraw_failure_preserves_native_save(tmp_path):
    ex = _executor(tmp_path)
    ex.model.FeatureManager.CreateCoordinateSystemUsingNumericalValues.return_value = _feature("CoordSys", 1)
    ex.op_coordinate_system("Origin", (0, 0, 0), (0, 0, 0))
    ex.model.GraphicsRedraw2.side_effect = RuntimeError("unavailable")
    result = ex.op_save_as("Saved", ".SLDPRT")
    assert result["preview_refs"]["redraw_error"] == "RuntimeError"
    assert Path(result["path"]).exists()


@pytest.mark.parametrize("ext", [".SLDPRT", ".SLDASM", ".SLDDRW"])
def test_preview_never_touches_other_documents(tmp_path, ext):
    ex = _executor(tmp_path)
    ex.op_coordinate_system("Origin", (0, 0, 0), (0, 0, 0))
    if ext == ".SLDPRT":
        ex.model = Mock()
        ex.model.SaveAs3.side_effect = lambda path, *_: Path(path).touch() or 0
    assert "preview_refs" not in ex.op_save_as("Other", ext)
    ex.model.ClearSelection2.assert_not_called()
    ex.model.BlankRefGeom.assert_not_called()

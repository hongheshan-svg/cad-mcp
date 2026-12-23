import asyncio

import pytest

from cadmcp.gateway import server
from test_module_board import _write
import retired_entries as retired


def setup_buffer():
    product = dict(file="box.step", sha256="1"*64, transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0],
                   operation_anchor="1/9/1", basis="trial", pieces_per_cycle=1, usable_fraction=.9,
                   fill_fraction=.25, extra_volume_mm3=0, piece_upper_g=5)
    vessel = dict(basis="trial", bore_mm=40, wall_mm=4, floor_mm=6, max_depth_mm=100, risk=1,
                  fixed_minor=250, per_mm_minor=2, manufacturing=1, installation=1)
    return dict(basis="trial", part_no="B1", material="HDPE", surface_treatment="无", currency="CNY",
                fastest_ms=4000, refill_delay_ms=1000, reserve_cycles=1,
                products={"box": product}, recipes={"single": ["box"]},
                vessels={"first": vessel, "cheap": dict(vessel, risk=2, fixed_minor=1)},
                depth_step_mm=5, bore_loss_mm=0, depth_loss_mm=0, min_wall_mm=3, min_floor_mm=5,
                wall_loss_mm=.5, floor_loss_mm=.5, headspace_mm=10, dead_volume_mm3=0, admission_gap_mm=1,
                max_outer_mm=50, max_height_mm=110, max_loaded_g=1000, tare_allowance_g=10)


def data():
    request = setup_buffer()
    products = request["products"]
    products.update(other=dict(products["box"], sha256="2"*64, pieces_per_cycle=2),
                    lid=dict(products["box"], sha256="3"*64, operation_anchor="2/9/1"))
    request["recipes"] = {"A": ["box", "lid"], "B": ["other", "lid"]}
    report = dict(feed_window=dict(cycle_limit_s=5.2, min_buffer_minutes=2, minimum_cycles_at_limit=24),
                  paragraphs={"3/1/1": "兼容2款产品"}, scenarios=[dict(name="OK"), dict(name="NG")],
                  operations=[dict(anchor=a, action="feed", routes=["OK", "NG"]) for a in ("1/9/1", "2/9/1")])
    return report, request, {k: dict(volume_mm3=320, size_mm=[8, 10, 4]) for k in products}


def test_native_side_view_matches_exact_end_and_rejects_doubled_diameter(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from cadmcp.adapters.solidworks import part_drawing_geometry as geometry
    from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor

    def edge(radius, z):
        result = Mock()
        curve = result.GetCurve.return_value
        curve.IsCircle.return_value = True
        curve.CircleParams = [0, 0, z, 0, 0, -1, radius]
        return result

    ex = SimpleNamespace(model=Mock(), _qi=lambda entity, kind: entity,
                         _set_dimension_affixes=Mock(), _delete_dimension=Mock(),
                         _native_view_dimension=Mock(return_value=dict(
                             projected_diameter=True, associative=True, nominal=True, value_mm=104)))
    view = Mock()
    ex.views = {"left": view}
    inner, top, base = edge(.022, .036), edge(.026, .036), edge(.026, 0)
    edges = [inner, top, base]
    monkeypatch.setattr(geometry, "visible_circles", lambda *_: [(None, None, e) for e in edges])
    rim = dict(center_mm=[0, 0, 0], axis=[0, 0, 1], diameter_mm=52)
    with pytest.raises(OpFailed, match="does not match"):
        SwExecutor.op_overall_dimension(ex, "left", "-y", 52, ref="overall_y", pos=[100, 100],
                                        orient="h", disc_rim=True, projected_rim=rim)
    ex.model.AddHorizontalDimension2.assert_called_once()
    ex.model.AddDiameterDimension2.assert_not_called()
    ex._delete_dimension.assert_called_once()
    data = ex.model.SelectionManager.CreateSelectData.return_value
    assert data.View is view
    base.Select4.assert_called_once_with(False, data)
    inner.Select4.assert_not_called()
    top.Select4.assert_not_called()
    edges.append(edge(.026, 0))
    with pytest.raises(OpFailed, match="one projected end rim"):
        geometry.select_projected_rim(ex, view, rim)


def tolerance_trial():
    report, raw, geometry = data()
    raw.update(max_outer_mm=54, tolerance=dict(basis="inspection", bore_mm=.6, outside_mm=.6,
               height_mm=.6, depth_mm=.6, eccentricity_mm=.5, outside_limit_mm=49.6, height_limit_mm=120))
    raw["vessels"]["first"]["stock"] = dict(basis="priced", pitch_mm=.5, wall_steps=2, floor_steps=2,
                                            per_wall_step_minor=30, per_floor_step_minor=8)
    return report, raw, geometry

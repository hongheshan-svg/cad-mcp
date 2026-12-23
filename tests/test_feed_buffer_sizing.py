import asyncio

import pytest

from cadmcp.feed_buffer import BufferStudy, _demand, _options, _screen
from cadmcp.gateway import server
from test_module_board import _write
from test_process_line import example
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


def test_mutually_exclusive_charges_and_limits():
    report, raw, geometry = data()
    study = BufferStudy(**raw)
    rows, demand = _demand(report, study, geometry)
    assert demand["vessels_required"] == 2 and demand["cycles"] == 32
    assert rows["box"]["charge"] == 36 and rows["other"]["charge"] == 72
    option = _screen(study, study.vessels["first"], rows, 2)
    assert option["critical"] == "other" and option["depth_mm"] == 85
    assert option["total_cost_minor"] == 2*(250+2*91)
    assert option["charges"]["other"]["space_limit_pcs"] == 73
    assert option["charges"]["other"]["extra_cycles"] == 0
    assert not option["issues"]
    limited = BufferStudy(**dict(raw, wall_loss_mm=2, floor_loss_mm=2, max_loaded_g=100,
                                 admission_gap_mm=20, max_height_mm=40, max_outer_mm=42))
    assert set(_screen(limited, limited.vessels["first"], rows, 2)["issues"]) >= {
        "side_wall", "floor", "outside", "height", "loaded_mass:other", "opening:lid"}


@pytest.mark.parametrize("bad", ["cycle", "window", "count", "anchor", "branch", "diagram", "duplicate",
                                 "orphan", "mix", "unknown", "same_file"])
def test_inconsistent_routes_or_recipes(bad):
    report, raw, geometry = data()
    if bad == "cycle":
        raw["fastest_ms"] = 5201
    elif bad == "window":
        del report["feed_window"]
    elif bad == "count":
        report["paragraphs"]["3/1/1"] = "兼容3款产品"
    elif bad == "anchor":
        raw["count_anchor"] = "3/2/1"
    elif bad == "branch":
        report["operations"][0]["routes"].pop()
    elif bad == "diagram":
        report["flow_diagram"] = {"matches_explicit_topology": False}
    elif bad == "duplicate":
        raw["recipes"]["B"] = ["lid", "box"]
    elif bad == "orphan":
        raw["products"]["third"] = dict(raw["products"]["box"], sha256="4"*64)
    elif bad == "mix":
        raw["recipes"]["B"] = ["box", "other"]
    elif bad == "unknown":
        raw["recipes"]["B"] = ["missing", "lid"]
    elif bad == "same_file":
        raw["products"]["other"]["sha256"] = "1"*64
    with pytest.raises(ValueError):
        _demand(report, BufferStudy(**raw), geometry)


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


def test_bore_series_scope_and_old_depth():
    report, raw, geometry = data()
    series = dict(pitch_mm=.1, increments=3, extra_per_increment_minor=4, basis="same grade")
    raw["vessels"]["first"]["series"] = series
    study = BufferStudy(**raw)
    variants = _options(study)
    assert len(variants) == 5 and variants["first+3"].bore_mm == 40.3
    assert variants["first+3"].fixed_minor == 262
    rows, _ = _demand(report, study, geometry)
    check = _screen(study, variants["first"], rows, 2, fixed_depth=9)
    assert check["available_litres"] == 0
    assert check["charges"]["box"]["min_fill_fraction"] is None
    assert check["charges"]["box"]["shortfall_pcs"] == 36
    geometry["box"]["size_mm"][2] = 90
    rows, _ = _demand(report, study, geometry)
    check = _screen(study, variants["first"], rows, 2, fixed_depth=60)
    assert "entry_height:box" in check["issues"]
    raw["vessels"]["first+1"] = raw["vessels"]["cheap"]
    with pytest.raises(ValueError, match="ambiguous"):
        _options(BufferStudy(**raw))
    del raw["vessels"]["first+1"]
    series["increments"] = 64
    raw["vessels"]["cheap"]["series"] = series
    with pytest.raises(ValueError, match="128"):
        _options(BufferStudy(**raw))


def tolerance_trial():
    report, raw, geometry = data()
    raw.update(max_outer_mm=54, tolerance=dict(basis="inspection", bore_mm=.6, outside_mm=.6,
               height_mm=.6, depth_mm=.6, eccentricity_mm=.5, outside_limit_mm=49.6, height_limit_mm=120))
    raw["vessels"]["first"]["stock"] = dict(basis="priced", pitch_mm=.5, wall_steps=2, floor_steps=2,
                                            per_wall_step_minor=30, per_floor_step_minor=8)
    return report, raw, geometry


def test_tolerance_extremes_are_independent_and_thickening_is_repriced():
    import math

    report, raw, geometry = tolerance_trial()
    study = BufferStudy(**raw)
    rows, _ = _demand(report, study, geometry)
    options = _options(study)
    original = _screen(study, options["first"], rows, 2)
    assert original["issues"] == ["side_wall", "floor"]
    assert original["envelope"]["min_wall_mm"] == 2.9
    assert original["envelope"]["min_floor_mm"] == 4.8
    stock = options["first+W1F1"]
    fixed = _screen(study, stock, rows, 2)
    assert not fixed["issues"]
    assert fixed["depth_mm"] == original["depth_mm"]
    assert fixed["envelope"]["min_wall_mm"] == 3.4
    assert fixed["envelope"]["min_floor_mm"] == 5.3
    assert fixed["envelope"]["radial_margin_mm"] == 0
    assert fixed["total_cost_minor"] == original["total_cost_minor"] + 2*(30+8+1)
    tare = math.pi/4*(49.6**2*(fixed["height_mm"]+.6)-39.4**2*(fixed["depth_mm"]-.6))*.00095+10
    assert fixed["tare_budget_g"] == pytest.approx(tare)
    assert fixed["charges"]["other"]["loaded_g"] == pytest.approx(tare+72*5)
    assert fixed["available_litres"] == pytest.approx(math.pi/4*39.4**2*(fixed["depth_mm"]-10.6)/1e6)
    raw["tolerance"].update(outside_limit_mm=49.599, height_limit_mm=fixed["height_mm"]+.599)
    raw.update(max_loaded_g=math.floor(tare+72*5))
    assert set(_screen(BufferStudy(**raw), stock, rows, 2)["issues"]) == {
        "outside_limit", "height_limit", "loaded_mass:other"}


@pytest.mark.parametrize("field", ["wall_steps", "floor_steps"])
def test_stock_limits_and_series_are_independent(field):
    report, raw, geometry = tolerance_trial()
    first = raw["vessels"]["first"]
    first["series"] = dict(basis="trial", pitch_mm=2, increments=2, extra_per_increment_minor=7)
    options = _options(BufferStudy(**raw))
    assert options["first+2+W1F1"].bore_mm == 44
    assert options["first+2+W1F1"].fixed_minor == 250+14+30+8
    first["stock"][field] = 0
    assert set(_options(BufferStudy(**raw))) == {"first", "first+1", "first+2", "cheap"}
    first["stock"][field] = 2
    raw["vessels"]["first+1+W1F1"] = raw["vessels"]["cheap"]
    with pytest.raises(ValueError, match="ambiguous"):
        _options(BufferStudy(**raw))


def test_larger_inspection_losses_still_apply():
    report, raw, geometry = tolerance_trial()
    raw.update(bore_loss_mm=1.1, depth_loss_mm=1.3, wall_loss_mm=1.6, floor_loss_mm=1.7)
    study = BufferStudy(**raw)
    rows, _ = _demand(report, study, geometry)
    result = _screen(study, _options(study)["first+W2F2"], rows, 2, fixed_depth=55)
    assert result["envelope"]["min_bore_mm"] == 38.9
    assert result["envelope"]["min_depth_mm"] == 53.7
    assert result["envelope"]["min_wall_mm"] == 3.4
    assert result["envelope"]["min_floor_mm"] == 5.3
    assert "outside_limit" in result["issues"]


def test_revision_reconstructs_previous_stock_only_for_verification():
    from cadmcp.feed_buffer import _existing_vessel

    _, raw, _ = tolerance_trial()
    raw["tolerance"].update(bore_mm=.4, outside_mm=.4, height_mm=.4, depth_mm=.4, eccentricity_mm=.2)
    options = _options(BufferStudy(**raw))
    assert "first+W1F1" not in options
    old = _existing_vessel("first+W1F1", options)
    assert (old.wall_mm, old.floor_mm) == (4.5, 6.5)
    assert "first+W1F1" not in options
    for code in ("first+W0F0", "first+W1F3", "first+W3F1", "first+W1F01", "cheap+W1F1",
                 "first+W1F1+W1F1", "unknown+W1F1", "first+W1F-1"):
        with pytest.raises(ValueError, match="prototype"):
            _existing_vessel(code, options)

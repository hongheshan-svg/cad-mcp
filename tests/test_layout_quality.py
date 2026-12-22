"""出图质量：引线/尺寸线不得穿过标注文字（D022）。"""
import math

import pytest

from cast_bracket import cast_base

from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import _seg_hits_box, _Svg, render


def test_grouped_tapped_note_clears_height_witness():
    from cadmcp.detailing import _view_box

    part = PartSpec(name="Plate", part_no="P", title="Plate", material="AL6061",
                    base=dict(type="extrude", thickness=12, profile=dict(shape="rect", width=48, height=30)),
                    features=[dict(feature="hole", name="AirPorts", type="tapped", face="top", size="M5",
                                   depth="through", pattern=dict(kind="grid", origin=[-7, 0],
                                                                 nx=2, ny=1, dx=14, dy=0))])
    spec = DrawingSpec(model="Plate", sheet="A3", scale=2, part_left_reserve_mm=25)
    plan = plan_part_drawing(spec, resolve_part(part), frame_left_mm=25)
    view = next(v for v in plan.views if v.type == "top")
    dim = next(d for d in plan.dims if d.ref == "AirPorts" and d.kind == "callout")
    assert dim.extra["label"]["text_at"][1] >= _view_box(view)[3]+5


def test_stacked_diameter_clears_plate_edges():
    from cadmcp.detailing import _view_box

    part = PartSpec(name="Plate", part_no="P", title="Plate", material="AL6061",
                    base=dict(type="extrude", thickness=6, profile=dict(shape="rect", width=52, height=26)),
                    features=[dict(feature="hole", name="Center", type="simple", face="top", size=6,
                                   depth="through", positions=[[0, 0]],
                                   diameter_tolerance=dict(lower=-.05, upper=.05)),
                              dict(feature="hole", name="Mount", type="simple", face="top", size=4.5,
                                   depth="through", positions=[[-18, 0], [18, 0]])])
    spec = DrawingSpec(model="Plate", sheet="A3", scale=2, part_left_reserve_mm=25)
    plan = plan_part_drawing(spec, resolve_part(part), frame_left_mm=25)
    view = next(v for v in plan.views if v.type == "top")
    dim = next(d for d in plan.dims if d.ref == "Center" and d.kind == "callout")
    _, low, _, high = _view_box(view)
    y = dim.extra["label"]["text_at"][1]
    assert min(abs(y-low), abs(y-high)) >= 5


def test_grouped_limits_keep_clear_of_adjacent_centre_marks():
    from cadmcp.detailing import _view_box

    part = PartSpec(name="Pair", part_no="Pair", title="Pair", material="AL6061",
                    base=dict(type="extrude", thickness=8, profile=dict(shape="rect", width=78, height=34)),
                    features=[dict(feature="hole", name="Stems", type="simple", face="top", size=8.5,
                                   depth="through", positions=[[-13.5, 0], [5.5, 0]],
                                   diameter_tolerance=dict(lower=-.05, upper=.05)),
                              dict(feature="hole", name="Mount", type="simple", face="top", size=4.5,
                                   depth="through", positions=[[-30, 0], [30, 0]]),
                              dict(feature="hole", name="KeyPin", type="simple", face="top", size=4.6,
                                   depth="through", positions=[[23, 11.5]],
                                   diameter_tolerance=dict(lower=-.05, upper=.05))])
    spec = DrawingSpec(model="Pair", sheet="A3", scale=2, part_left_reserve_mm=25)
    plan = plan_part_drawing(spec, resolve_part(part), frame_left_mm=25)
    view = next(v for v in plan.views if v.type == "top")
    label = next(d.extra["label"] for d in plan.dims if d.ref == "Stems" and d.kind == "callout")
    x0, y0, x1, y1 = _view_box(view)
    start, stop = sorted((label["elbow"][0], label["end"][0]))
    for x in (-13.5, 5.5):
        center = (x0+x1)/2 + x*view.scale
        if start-1 < center < stop+1:
            assert abs(label["text_at"][1]-(y0+y1)/2) > 18


def test_seg_hits_box():
    assert _seg_hits_box(0, 0, 10, 10, 4, 4, 6, 6)
    assert not _seg_hits_box(0, 0, 10, 0, 4, 1, 6, 3)
    assert _seg_hits_box(5, 5, 5, 5.1, 4, 4, 6, 6)  # 线段完全在框内


def test_crossing_detected():
    s = _Svg(420, 297)
    s.text(10, 10, "Ra 1.6", 3)
    s.line(6, 11, 30, 11, 0.18)
    assert s.crossings() == ["Ra 1.6"]
    s2 = _Svg(420, 297)
    s2.text(10, 10, "Ra 1.6", 3)
    s2.line(6, 9.5, 30, 9.5, 0.18)  # 文字下方的标注横线不算
    assert s2.crossings() == []


def test_casting_drawing_no_crossings():
    p = resolve_part(PartSpec.model_validate(cast_base()))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_open_edge_step_leader_selects_the_retained_wall_in_the_side_view():
    model = resolve_part(PartSpec.model_validate({
        "name": "LStand", "part_no": "LS-01", "title": "台阶架", "material": "AL6061",
        "base": {"type": "extrude", "thickness": 32, "profile": {"shape": "polygon", "points": [
            [-23, -22], [23, -22], [23, -9], [28, -2], [28, 22], [-28, 22], [-28, -2], [-23, -9],
        ]}},
        "features": [{"feature": "pocket", "name": "RearStep", "face": "bottom", "depth": 21,
                      "profile": {"shape": "rect", "width": 60, "height": 5.5, "center": [0, -20.75]}}],
    }))
    drawing = DrawingSpec(model=model.name, sections="none", sheet="A4", orientation="landscape", scale=1)
    plan = plan_part_drawing(drawing, model)
    step, = (dim for dim in plan.dims if dim.ref == "RearStep")
    assert step.view == "left" and step.at == (18, 10.5)


def test_polygon_reentrant_fillet_uses_real_arc_and_ordinate_tangency():
    model = resolve_part(PartSpec.model_validate({
        "name": "NotchedPlate", "part_no": "NP-01", "title": "缺口板", "material": "AL6061",
        "base": {"type": "extrude", "thickness": 5,
            "profile": {"shape": "polygon", "points": [[0, 0], [60, 0], [60, 30], [20, 30], [20, 20], [0, 20]]}},
        "features": [{"feature": "fillet", "name": "InsideCorner", "size": 2,
                      "edges": "points", "points": [[20, 20, 2.5]]}],
    }))
    plan = plan_part_drawing(DrawingSpec(model=model.name), model)
    dimensions = {dim.ref: dim for dim in plan.dims}

    assert dimensions["ord:top.y=20"].at == (18.0, 20.0)
    anchor = dimensions["InsideCorner"].at
    assert anchor[0] < 20 and anchor[1] > 20
    assert math.isclose(math.dist(anchor, (18.0, 22.0)), 2.0)


def test_large_hole_label_leaves_view_from_contour():
    """大孔标注：引线从孔轮廓沿径向引出（箭头），带框格的标注不骑在视图轮廓线上。"""
    p = resolve_part(PartSpec.model_validate(cast_base()))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    v = next(v for v in plan.views if v.type == "top")
    cx, cy = v.origin_on_sheet
    w, h = v.size_mm
    big = max(p.holes, key=lambda h_: h_.max_dia)
    d = next(d for d in plan.dims if d.kind == "callout" and d.ref == big.name)
    lb = d.extra["label"]
    assert lb.get("on_edge")
    hx, hy = d.at
    from cadmcp.detailing import _uv_sheet
    sx, sy = _uv_sheet(v, p.bbox, (hx, hy))
    r = big.max_dia / 2 * v.scale
    assert abs(((lb["anchor"][0] - sx) ** 2 + (lb["anchor"][1] - sy) ** 2) ** 0.5 - r) < 0.05
    x0, x1 = sorted((lb["elbow"][0], lb["end"][0]))
    y0, y1 = lb["elbow"][1] - 7, lb["elbow"][1] + 4  # 标注文字 + 下方框格
    vx0, vx1, vy0, vy1 = cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2
    outside = x1 < vx0 or x0 > vx1 or y0 > vy1 or y1 < vy0
    inside = vx0 < x0 and x1 < vx1 and vy0 < y0 and y1 < vy1
    assert outside or inside  # 不骑在视图轮廓线上


def test_a4_counterbore_callout_clears_isometric_view_after_revision():
    part = resolve_part(PartSpec.model_validate({
        "name": "Plate", "part_no": "P-1", "title": "底座板", "material": "AL6061",
        "surface_treatment": "本色硬质阳极",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 66, "height": 50}, "thickness": 15},
        "features": [
            {"feature": "pocket", "name": "Relief", "depth": 3, "profile": {"shape": "rect", "width": 66, "height": 14},
             "width_tolerance": {"upper": .12}, "floor_thickness_tolerance": {"upper": .05, "lower": -.05}},
            {"feature": "hole", "name": "MountSlots", "type": "slot", "size": "M5", "slot_length": 11,
             "pattern": {"kind": "grid", "nx": 2, "ny": 2, "dx": 42, "dy": 35, "origin": [-21, -17.5]}},
            {"feature": "hole", "name": "ReverseCounterbores", "face": "bottom", "type": "counterbore", "size": "M6",
             "counterbore": {"diameter": 11, "depth": 6.5}, "positions": [[-23, 0], [23, 0]]},
            {"feature": "chamfer", "name": "CornerChamfers", "edges": "outer_vertical", "size": 3},
        ],
    }))
    drawing = DrawingSpec(model=part.name, sheet="A4", orientation="landscape", scale=1., sections="none",
                          centered_slot_grid="MountSlots", surface_finish="Ra 3.2",
                          notes=["槽底加工面等高。", "腰形通槽成品长 16.5 mm。", "未注倒角 C0.3 或圆角 R0.3。", "审图试件"],
                          views=[{"type": "front"}, {"type": "top"}, {"type": "left"}, {"type": "iso", "scale": .5}],
                          revisions=[{"rev": "A0", "description": "首次发布", "date": "2027-01-15"}])
    plan = plan_part_drawing(drawing, part, frame_left_mm=15)
    iso = next(view for view in plan.views if view.type == "iso")
    label = next(dim.extra["label"] for dim in plan.dims if dim.ref == "ReverseCounterbores")
    left, right = sorted((label["elbow"][0], label["end"][0]))
    cx, cy = iso.origin_on_sheet
    half_w, half_h = (size / 2 for size in iso.size_mm)
    elbow_y = label["elbow"][1]
    assert (right <= cx - half_w - 2 or left >= cx + half_w + 2
            or elbow_y >= cy + half_h + 4 or elbow_y + 4 <= cy - half_h - 2)
    slots = next(dim.extra["label"] for dim in plan.dims if dim.ref == "MountSlots")
    slot_left, slot_right = sorted((slots["elbow"][0], slots["end"][0]))
    assert right <= slot_left or slot_right <= left or abs(elbow_y - slots["elbow"][1]) >= 5


@pytest.mark.parametrize("sheet", ["A4", "A3"])
def test_landscape_short_notch_leaders_and_external_counterbore_notes(sheet):
    part = resolve_part(PartSpec.model_validate({
        "name": "PickupFixture", "part_no": "P-1", "title": "取料夹具", "material": "45#",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 66, "height": 38}, "thickness": 10.5},
        "features": [
            {"feature": "pocket", "name": name, "depth": "through",
             "profile": {"shape": "rect", "width": 11.4, "height": 2.2, "center": [3, y]}}
            for name, y in (("LowerNotch", -17.9), ("UpperNotch", 17.9))
        ] + [
            {"feature": "hole", "name": "Mounts", "type": "counterbore", "size": "M4",
             "positions": [[-21, -11], [-21, 11], [-7, -11], [-7, 11]], "counterbore": {"diameter": 8, "depth": 6.4}},
            {"feature": "hole", "name": "RearMounts", "face": "bottom", "type": "counterbore", "size": "M5",
             "positions": [[24, -11], [24, 11]], "counterbore": {"diameter": 10, "depth": 7.2}},
        ],
    }))
    spec = DrawingSpec(model=part.name, sheet=sheet, orientation="landscape", scale=1.5, sections="none",
                       notes=["两侧缺口宽 11.4，深 2.2。", "孔口倒角，槽内清角。"],
                       views=[{"type": "front"}, {"type": "top"}, {"type": "left"}, {"type": "iso", "scale": 1}])
    plan = plan_part_drawing(spec, part, frame_left_mm=10 if sheet == "A4" else 25)
    top = next(view for view in plan.views if view.type == "top")
    low = top.origin_on_sheet[1] - top.size_mm[1] / 2
    high = top.origin_on_sheet[1] + top.size_mm[1] / 2
    labels = {dim.ref: dim.extra["label"] for dim in plan.dims if dim.extra and "label" in dim.extra}
    assert labels["LowerNotch"]["elbow"][1] < low
    assert labels["UpperNotch"]["elbow"][1] > high
    for ref in ("Mounts", "RearMounts"):
        label = labels[ref]
        assert label["text_at"][1] < low - 2 or label["text_at"][1] > high + 4


def test_dimension_lines_through_text_are_detected():
    """D022 也查尺寸线/尺寸界线（线宽 = 细实线）压字；竖排数字贴着界线不算。"""
    from cadmcp.render_svg import THIN, _Svg
    s = _Svg(100, 100)
    s.text(50, 50, "Ra 0.8", 3)
    s.line(52, 40, 52, 60, THIN)
    assert s.crossings() == ["Ra 0.8"]
    s2 = _Svg(100, 100)
    s2.text(35.5, 50, "0", 2.5, "middle", -90)
    s2.line(36, 40, 36, 60, THIN)
    assert s2.crossings() == []


def test_narrow_section_width_text_moves_outside():
    """键槽宽 6N9 带偏差比槽宽长：文字移到尺寸界线外，不被界线穿过；轴端键槽从轴端面定位。"""
    import sys
    sys.path.insert(0, "tests")
    from test_gear import GS, _p
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec
    from cadmcp.render_svg import render
    p = _p(GS)
    plan = plan_part_drawing(DrawingSpec(model="GS1"), p)
    pos = next(d for d in plan.dims if d.ref == "KW_pos")
    assert pos.at == (140, 146)
    assert not render(plan, p)[1]["crossings"]

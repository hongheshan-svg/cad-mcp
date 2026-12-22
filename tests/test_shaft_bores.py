"""套类/空心轴：内孔（通孔、盲孔、沉孔）建模、主视图原位全剖、内孔尺寸与偏差。"""
import math
from types import SimpleNamespace

import pytest

from cadmcp.adapters.creo.compile import compile_part_tk as creo_part
from cadmcp.adapters.creo.drawing import tk_detail_ops
from cadmcp.adapters.solidworks.compile import compile_drawing, compile_part
from cadmcp.detailing import bore_dia_place, plan_part_drawing, shaft_breaks, shaft_dia_z
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import render

SL = {"name": "SL1", "part_no": "SL-01", "title": "轴套", "material": "45#",
      "base": {"type": "shaft", "chamfer": 1, "steps": [
          {"length": 12, "diameter": 60}, {"length": 48, "diameter": 45, "tolerance": "n6"}],
          "bores": [{"diameter": 30, "tolerance": "H7"}, {"diameter": 36, "length": 8, "side": "start"}]}}


def _p(spec=SL):
    return resolve_part(PartSpec.model_validate(spec))


def test_explicit_shaft_diameter_deviations_survive_the_drawing_plan():
    raw = {**SL, "base": {"type": "shaft", "bores": [{"diameter": 19}],
                          "steps": [{"length": 430, "diameter": 24,
                                     "diameter_tolerance": {"upper": 0, "lower": "Minimum"}}]},
           "parameters": {"Minimum": -.052}}
    part = _p(raw)
    plan = plan_part_drawing(DrawingSpec(model=part.name, broken_view=False, fit_deviations=False), part)
    dim = next(dim for dim in plan.dims if dim.ref == "step0_dia")
    op = next(op for op in compile_drawing(plan, "tube.SLDPRT") if op.args.get("ref") == dim.ref)
    assert dim.text == "Φ24(0/-0.052)"
    assert dim.value == op.args["expected"] == 24
    assert op.args["deviations"] == (-.052, 0.) and not op.args.get("hide_text")

    raw["parameters"]["Minimum"] = .01
    with pytest.raises(CadError, match="invalid diameter limits"):
        _p(raw)
    raw["base"]["steps"][0]["tolerance"] = "h6"
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="requires no fit code"):
        _p(raw)


def test_resolve_bores_and_mass():
    p = _p()
    assert [(b["z0"], b["z1"], b["through"]) for b in p.shaft_bores] == [(0, 60, True), (0, 8, False)]
    solid = _p({**SL, "base": {**SL["base"], "bores": []}})
    assert p.volume_mm3 < solid.volume_mm3


def test_hollow_shaft_length_dimensions_pick_exposed_shoulder_edges():
    spec = {**SL, "base": {"type": "shaft", "chamfer": 0, "steps": [
        {"length": 20, "diameter": 25}, {"length": 38, "diameter": 36}, {"length": 24, "diameter": 20}],
        "bores": [{"diameter": 10, "tolerance": "H7"}]}}
    plan = plan_part_drawing(DrawingSpec(model="SL1", broken_view=False), _p(spec))
    view = plan.views[0]
    dims = {dim.ref: dim for dim in plan.dims}
    pts = dims["step1_len"].extra["sheet_pts"]
    offsets = [(view.origin_on_sheet[1] - y) / view.scale for _, y in pts]
    assert 12.5 < offsets[0] < 18
    assert 10 < offsets[1] < 18
    assert dims["step0_len"].extra["sheet_pts"][1] == pts[0]
    assert dims["step2_len"].extra["sheet_pts"][0] == pts[1]


@pytest.mark.parametrize("bores,msg", [
    ([{"diameter": 44}], "壁厚"),
    ([{"diameter": 20, "length": 40, "side": "start"}, {"diameter": 25, "length": 30, "side": "end"}], "重叠"),
])
def test_bad_bores(bores, msg):
    with pytest.raises(CadError, match=msg):
        _p({**SL, "base": {**SL["base"], "bores": bores}})


def test_hollow_shaft_keyway():
    """空心轴键槽：转到主视图上方（−Y），全剖显示槽深；断面图带内孔；键槽底壁厚校验。"""
    spec = {**SL, "features": [{"feature": "keyway", "name": "KW", "step": 1, "length": 28}]}
    sp = PartSpec.model_validate(spec)
    p = resolve_part(sp)
    kw = next(f for f in p.shaft_features if f["kind"] == "keyway")
    assert kw["angle"] == 270
    plan = plan_part_drawing(DrawingSpec(model="SL1"), p)
    assert [v.type for v in plan.views] == ["front", "section"]
    svg, out = render(plan, p)
    assert not out["crossings"] and not out["collisions"]
    cut = next(o for o in compile_part(sp, p) if o.op == "keyway_cut" and o.args["feature"] == "KW")
    assert cut.args["flip"] is True
    with pytest.raises(CadError, match="键槽底"):
        _p({**spec, "base": {**SL["base"], "bores": [{"diameter": 33}]}})
    with pytest.raises(CadError, match="270"):
        _p({**SL, "features": [{"feature": "keyway", "name": "KW", "step": 1, "length": 28, "angle": 90}]})


def test_drawing_full_section_and_dims():
    p = _p()
    plan = plan_part_drawing(DrawingSpec(model="SL1"), p)
    texts = [d.text for d in plan.dims]
    assert "Φ30H7(+0.021/0)" in texts and "Φ36" in texts and "8" in texts
    assert plan.views[0].full_section and plan.views[0].full_section["depth"] == 30
    svg, out = render(plan, p)
    assert "hollowU" in svg and not out["crossings"] and not out["collisions"]
    # 外径尺寸线放在实壁较厚处，内孔尺寸线不与之重叠
    assert 8 <= shaft_dia_z(p, 0) <= 12
    assert abs(bore_dia_place(p, 1, plan.scale) - shaft_dia_z(p, 0)) * plan.scale >= 4
    # 原生：剖视中端面/孔底选边点在有线的位置
    depth = next(d for d in plan.dims if d.ref == "BORE2_depth")
    (x0, y0), (x1, y1) = depth.extra["sheet_pts"]
    cy = plan.views[0].origin_on_sheet[1]
    assert abs(y0 - cy) > 18 * plan.scale and abs(y1 - cy) < 18 * plan.scale


def test_native_ops():
    spec = PartSpec.model_validate(SL)
    p = resolve_part(spec)
    sw = compile_part(spec, p)
    recess = next(o for o in sw if o.op == "revolve" and o.args["feature"] == "BORE2")
    profile = next(o for o in sw if o.op == "sketch_polyline_3d" and o.args["sketch"] == recess.args["sketch"])
    assert recess.args["cut"] and profile.args["points"] == [[0, 0, 0], [0, 18, 0], [0, 18, 8], [0, 0, 8]]
    bore, = [o for o in sw if o.op == "extrude_cut" and o.args["feature"] == "BORE1"]
    assert bore.args["end"] == "through_all"
    plan = plan_part_drawing(DrawingSpec(model="SL1"), p)
    ops = compile_drawing(plan, "SL1.SLDPRT")
    bo = next(o for o in ops if o.op == "broken_out_section")
    assert bo.args["view"] == "front" and bo.args["depth"] == 30 and len(bo.args["points"]) == 4
    creo = creo_part(spec, p)
    assert sum(1 for o in creo if o.op == "tk.feat.extrude" and o.args.get("op") == "cut") == 2
    sec = [o for o in tk_detail_ops(plan) if o.op == "tk.drw.section"]
    assert sec and sec[0].args["kind"] == "local"


def test_solidworks_end_recess_opens_at_the_designated_shaft_end():
    spec = PartSpec.model_validate({**SL, "base": {**SL["base"], "bores": [
        SL["base"]["bores"][0], {"diameter": 36, "length": 8, "side": "end"}]}})
    ops = compile_part(spec, resolve_part(spec))
    recess = next(op for op in ops if op.op == "revolve" and op.args["feature"] == "BORE2")
    profile = next(op for op in ops if op.op == "sketch_polyline_3d" and op.args["sketch"] == recess.args["sketch"])
    assert recess.args["cut"] and profile.args["points"] == [[0, 0, 52], [0, 18, 52], [0, 18, 60], [0, 0, 60]]


def test_counterbore_drawing_picks_only_the_exposed_through_bore_wall():
    spec = {**SL, "base": {"type": "shaft", "steps": [{"length": 18, "diameter": 22}],
                          "bores": [{"diameter": 5.5}, {"diameter": 10, "length": 8, "side": "end"}]}}
    part = _p(spec)
    assert 0 < bore_dia_place(part, 0, 2) < 10
    plan = plan_part_drawing(DrawingSpec(model=part.name, scale=2), part)
    dims = {op.args["ref"]: op for op in compile_drawing(plan, "pin.SLDPRT") if op.op == "shaft_dimension"}
    assert dims["bore0_dia"].args["expected"] == 5.5
    assert dims["BORE2_depth"].args["expected"] == 8
    assert dims["BORE2_depth"].args["bore_rims"] == [10, 18, 5, 18]


def test_shaft_end_taper_resolves_profile_volume_and_planned_cylinder_dimension():
    spec = PartSpec.model_validate({**SL, "parameters": {"Tip": 16}, "base": {
        "type": "shaft", "steps": [{"length": 18, "diameter": 22}],
        "end_tapers": [{"side": "end", "length": 8, "end_diameter": "Tip"}],
    }})
    part = resolve_part(spec)
    expected = math.pi * (10 * 11**2 + 8 * (11**2 + 11 * 8 + 8**2) / 3)
    assert part.volume_mm3 == pytest.approx(expected)
    assert (part.taper_radius(10, 11), part.taper_radius(14, 11), part.taper_radius(18, 11)) == (11, 9.5, 8)
    assert 0 < shaft_dia_z(part, 0, 2) < 10
    ops = compile_part(spec, part)
    profile = next(op for op in ops if op.op == "sketch_shaft_half_profile")
    assert profile.args["end_tapers"] == {"end": (8, 16)}
    assert ops[-2].op == "verify_shaft_end_tapers"
    plan = plan_part_drawing(DrawingSpec(model=part.name, scale=2), part)
    assert any("理论端径 Φ16" in note and "8 mm" in note for note in plan.notes)
    svg, _ = render(plan, part)
    assert "Φ16" in svg

    raw = spec.model_dump()
    raw["base"]["bores"] = [{"diameter": 15}]
    with pytest.raises(CadError, match="壁厚"):
        resolve_part(PartSpec.model_validate(raw))
    raw["base"]["bores"] = [{"diameter": 15, "length": 5, "side": "start"}]
    assert resolve_part(PartSpec.model_validate(raw)).shaft_bores[0]["z1"] == 5


def test_start_taper_keeps_its_end_circle_in_the_full_length_preview():
    spec = PartSpec.model_validate({**SL, "base": {
        "type": "shaft", "steps": [{"length": 220, "diameter": 22}],
        "end_tapers": [{"side": "start", "length": 35, "end_diameter": 16}],
        "bores": [{"diameter": 8}],
    }})
    part = resolve_part(spec)
    assert shaft_breaks(part) == []
    plan = plan_part_drawing(DrawingSpec(model=part.name, sections="none", broken_view=True,
                                        views=[{"type": "front"}, {"type": "left"}]), part)
    view = next(v for v in plan.views if v.type == "left")
    cx, cy = view.origin_on_sheet
    svg, _ = render(plan, part)
    assert f"<circle cx='{cx:.2f}' cy='{plan.sheet_size[1] - cy:.2f}' r='{8 * view.scale:.2f}'" in svg


def test_solidworks_end_taper_readback_extends_trimmed_cone_without_using_its_rounds():
    from cadmcp.adapters.solidworks.executor import OpFailed
    from cadmcp.adapters.solidworks.shaft import verify_end_tapers

    def ring(z, radius):
        curve = SimpleNamespace(IsCircle=lambda: True, CircleParams=(0, 0, z / 1000, 0, 0, 1, radius / 1000))
        return SimpleNamespace(GetCurve=lambda: curve)

    cone = SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsCone=lambda: True),
                           GetEdges=lambda: [ring(11.2, 10.55), ring(17.2, 8.3)])
    body = SimpleNamespace(GetFaces=lambda: [cone])
    executor = SimpleNamespace(model=SimpleNamespace(GetBodies2=lambda *_: [body]),
                               _qi=lambda item, _: item, _k=lambda _, default: default)
    assert verify_end_tapers(executor, [(18, 22)], {"end": (8, 16)}) == {
        "end": {"length_mm": 8, "end_diameter_mm": 16, "observed_axial_interval_mm": [11.2, 17.2]}}
    with pytest.raises(OpFailed, match="does not match"):
        verify_end_tapers(executor, [(18, 22)], {"end": (8, 15.5)})


def test_bore_precision_targets_and_auto():
    from cadmcp import rules
    p0 = _p()
    assert any(f["rule"] == "G004" and f["target"] == "bore:0" for f in rules.check_part(p0))
    p = _p({**SL, "auto_precision": True})
    assert [(d["name"], d["target"]) for d in p.datums] == [("A", "bore:0")]
    assert [(g["type"], g["target"], g["datums"]) for g in p.geotols] == [("circular_runout", "step:1", ["A"])]
    assert {r["target"] for r in p.roughness} == {"bore:0", "step:1"}
    assert not any(f["rule"] == "G004" for f in rules.check_part(p))
    plan = plan_part_drawing(DrawingSpec(model="SL1"), p)
    dat = next(d for d in plan.dims if d.kind == "datum")
    zd = bore_dia_place(p, 0, plan.scale)
    assert dat.at == (zd, -15) and dat.extra["normal"] == (0, -1)  # 与孔径尺寸线对齐 → 以孔轴线为基准
    ra = next(d for d in plan.dims if d.ref == "ra:bore:0")
    assert ra.extra["normal"] == (0, 1)  # 立在下孔壁上（孔内）
    svg, out = render(plan, p)
    assert not out["crossings"] and not out["collisions"]


def test_bad_bore_target():
    with pytest.raises(CadError, match="invalid target"):
        _p({**SL, "datums": [{"name": "A", "target": "bore:5"}]})


def test_hub_keyway_sleeve():
    spec = {**SL, "base": {**SL["base"], "bores": [{"diameter": 30, "tolerance": "H7", "keyway": True},
                                                   {"diameter": 36, "length": 8, "side": "start"}]}}
    sp = PartSpec.model_validate(spec)
    p = resolve_part(sp)
    assert p.shaft_bores[0]["kw"] == {"name": "BORE1_KW", "width": 8.0, "t2": 3.3, "top": 18.3}
    plan = plan_part_drawing(DrawingSpec(model="SL1"), p)
    assert [v.type for v in plan.views] == ["front", "left"]
    texts = {d.ref: d.text for d in plan.dims}
    assert texts["BORE1_KW_w"] == "8JS9(+0.018/-0.018)" and texts["BORE1_KW_t"] == "33.3(+0.2/0)"
    assert next(d for d in plan.dims if d.ref == "bore0_dia").view == "left"  # 剖切面过键槽：孔径移到左视图
    svg, out = render(plan, p)
    assert not out["crossings"] and not out["collisions"]
    sw = compile_part(sp, p)
    kw = next(o for o in sw if o.op == "sketch_polyline_closed" and o.args["sketch"] == "SK_BORE1_KW")
    assert min(y for _, y in kw.args["points"]) == -18.3  # 键槽在 −Y（SW 主视图朝上）
    ops = compile_drawing(plan, "SL1.SLDPRT")
    assert any(o.op == "model_view" and o.args["view"] == "left" and o.args["sw_view"] == "*Back" for o in ops)
    assert {o.args["ref"] for o in ops if o.op == "shaft_dimension" and o.args["view"] == "left"} == {"BORE1_KW_w", "BORE1_KW_t"}
    assert any(o.op == "tk.feat.extrude" and o.args["feature"] == "BORE1_KW" for o in creo_part(sp, p))
    with pytest.raises(CadError, match="GB/T 1095"):
        resolve_part(PartSpec.model_validate({**SL, "base": {**SL["base"], "bores": [{"diameter": 30, "keyway": True, "keyway_width": 7}]}}))


def test_plain_through_bore_tube():
    """光管（通孔、无台阶）：直径尺寸选位没有任何障碍线时不出错。"""
    p = _p({**SL, "base": {"type": "shaft", "steps": [{"length": 50, "diameter": 40}], "bores": [{"diameter": 30}]}})
    plan = plan_part_drawing(DrawingSpec(model="SL1"), p)
    assert not render(plan, p)[1]["crossings"]


TS = {"name": "TS1", "part_no": "TS-01", "title": "螺纹套", "material": "45#",
      "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 20, "diameter": 42}, {"length": 35, "diameter": 36}],
               "bores": [{"diameter": 28, "tolerance": "H7"}]},
      "features": [{"feature": "thread", "name": "T1", "step": 1, "size": "M36x1.5", "length": 25},
                   {"feature": "groove", "name": "U1", "type": "undercut", "step": 1, "position": 7, "width": 3, "depth": 1}]}


def test_threaded_sleeve():
    """套类外螺纹：剖视中小径细实线、终止线只画牙高部分；薄壁报错。"""
    sp = PartSpec.model_validate(TS)
    p = resolve_part(sp)
    plan = plan_part_drawing(DrawingSpec(model="TS1"), p)
    assert {"M36×1.5-6g", "Φ28H7(+0.021/0)"} <= {d.text for d in plan.dims}
    svg, out = render(plan, p)
    assert not out["crossings"] and not out["collisions"]
    assert any(o.op == "cosmetic_thread" for o in compile_part(sp, p))
    bad = {**TS, "base": {**TS["base"], "bores": [{"diameter": 33}]}}
    with pytest.raises(CadError, match="壁厚不足"):
        resolve_part(PartSpec.model_validate(bad))

"""矩形外花键（GB/T 1144-2001 规格与公差带，GB/T 4459.3 画法）。"""
import json

import pytest

from cadmcp import standards
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def _shaft(feat, steps=None):
    return {"name": "SP1", "part_no": "SP-1", "title": "花键轴", "material": "40Cr",
            "base": {"type": "shaft", "chamfer": 1, "steps": steps or [
                {"length": 30, "diameter": 20, "tolerance": "k6"}, {"length": 40, "diameter": 25},
                {"length": 60, "diameter": 26}, {"length": 25, "diameter": 20, "tolerance": "k6"}]},
            "features": [feat]}


def test_table_lookup_and_ambiguity():
    assert standards.rect_spline(None, 26) == {"N": 6, "d": 23.0, "D": 26.0, "B": 6.0, "C": 0.2, "r": 0.1, "series": "light"}
    assert standards.rect_spline("8x32x38x6", 38)["series"] == "medium"
    with pytest.raises(CadError, match="两系列"):
        standards.rect_spline(None, 32)  # 6×28×32×7 轻 / 6×26×32×6 中
    assert standards.rect_spline(None, 32, "medium")["d"] == 26
    with pytest.raises(CadError, match="无大径"):
        standards.rect_spline(None, 27)
    with pytest.raises(CadError, match="无矩形花键规格"):
        standards.rect_spline("6x23x26x7", 26)


def test_a11_deviation():
    assert standards.limit_deviations(26, "a11") == (-0.3, -0.43)
    assert standards.limit_deviations(46, "a11") == (-0.32, -0.48)  # 40–50：es −320，IT11 160


def test_resolve_profile_and_code():
    p = resolve_part(PartSpec.model_validate(_shaft({"feature": "spline", "name": "SPL", "step": 2, "length": 45})))
    f = next(f for f in p.shaft_features if f["kind"] == "spline")
    assert f["code"] == "6×23f7×26a11×6d10" and f["callout"].endswith("GB/T 1144-2001")
    assert (f["z0"], f["z1"], f["full"]) == (85.0, 130.0, False)
    rs = [(x * x + y * y) ** 0.5 for x, y in f["points"]]
    assert abs(min(rs) - 11.5) < 1e-3 and abs(max(rs) - 13.0) < 1e-3
    fixed = resolve_part(PartSpec.model_validate(_shaft({"feature": "spline", "name": "S", "step": 2, "fit": "fixed"})))
    assert next(f for f in fixed.shaft_features if f["kind"] == "spline")["code"] == "6×23h7×26a11×6h10"


def test_invalid_specs():
    bad = [{"length": 30, "diameter": 27}, {"length": 20, "diameter": 30}]
    with pytest.raises(CadError, match="大径"):
        resolve_part(PartSpec.model_validate(_shaft({"feature": "spline", "name": "S", "step": 0}, bad)))  # Φ27 非表中大径
    steps = [{"length": 30, "diameter": 26, "tolerance": "h7"}, {"length": 20, "diameter": 30}]
    with pytest.raises(CadError, match="公差"):
        resolve_part(PartSpec.model_validate(_shaft({"feature": "spline", "name": "S", "step": 0}, steps)))


def test_drawing_label_table_and_lines():
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(_shaft({"feature": "spline", "name": "SPL", "step": 2, "length": 45})))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    svg, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []
    dia = next(d for d in plan.dims if d.ref == "step2_dia")
    assert dia.text == "⊓6×23f7×26a11×6d10"
    x = dia.extra["sheet_pts"][0][0]
    fv = next(v for v in plan.views if v.type == "front")
    from cadmcp.detailing import shaft_sx
    assert shaft_sx(fv, None, 85.0) < x < shaft_sx(fv, None, 130.0)  # 直径线落在花键工作长度内
    assert any(d.ref == "SPL_len" and d.value == 45 for d in plan.dims)
    rows = {r[0]: r[2] for r in plan.gear_table["rows"]}
    assert rows["小径"] == "Φ23f7(-0.020/-0.041)" and rows["大径"] == "Φ26a11(-0.300/-0.430)" and rows["键宽"] == "6d10(-0.030/-0.078)"


def test_native_ops_cut_profile():
    from cadmcp.adapters.creo.compile import compile_part_tk as creo
    from cadmcp.adapters.solidworks.compile import compile_part as sw
    spec = PartSpec.model_validate(_shaft({"feature": "spline", "name": "SPL", "step": 2, "length": 45}))
    p = resolve_part(spec)
    ops = sw(spec, p)
    cut = next(o for o in ops if o.op == "keyway_cut" and o.args.get("feature") == "SPL")
    assert cut.args["start_offset"] == 85.0 and cut.args["depth"] == 45.0
    assert any("SPL" in json.dumps(o.args, default=str, ensure_ascii=False) and "extrude" in o.op for o in creo(spec, p))


def _hub(spl, **bore):
    return {"name": "HUB1", "part_no": "HB-1", "title": "花键套", "material": "45#",
            "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 20, "diameter": 60}, {"length": 40, "diameter": 45}],
                     "bores": [{"diameter": 23, "spline": spl, **bore}]}, "features": []}


def test_internal_lookup_and_code():
    assert standards.rect_spline_hole(None, 23)["D"] == 26  # 缺省轻系列
    assert standards.rect_spline_hole(None, 23, "medium")["D"] == 28
    assert standards.rect_spline_hole(None, 16)["series"] == "medium"  # 11–21 只有中系列
    with pytest.raises(CadError, match="小径"):
        standards.rect_spline_hole(None, 24)
    p = resolve_part(PartSpec.model_validate(_hub({})))
    s = p.shaft_bores[0]["spl"]
    assert s["code"] == "6×23H7×26H10×6H9" and s["length"] == 60
    ht = resolve_part(PartSpec.model_validate(_hub({"heat_treated": True})))
    assert ht.shaft_bores[0]["spl"]["code"].endswith("×6H11")


def test_internal_invalid():
    for bore, msg in (({"length": 30}, "通孔"), ({"keyway": True}, "键槽"), ({"tolerance": "H7"}, "公差")):
        with pytest.raises(CadError, match=msg):
            resolve_part(PartSpec.model_validate(_hub({}, **bore)))


def test_internal_drawing_and_ops():
    from cadmcp.adapters.solidworks.compile import compile_part as sw
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.render_svg import render
    spec = PartSpec.model_validate(_hub({}))
    p = resolve_part(spec)
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []
    assert any(v.type == "left" for v in plan.views)  # 端视图画齿形
    mark = next(d for d in plan.dims if d.ref == "BORE1_SPL_mark")
    assert mark.view == "left" and mark.text == "⊓6×23H7×26H10×6H9"
    assert not any(d.ref == "bore0_dia" for d in plan.dims)
    rows = {r[0]: r[2] for r in plan.gear_table["rows"]}
    assert rows["花键类型"] == "矩形内花键" and rows["大径"] == "Φ26H10(+0.084/0)" and rows["键槽宽"] == "6H9(+0.030/0)"
    cut = next(o for o in sw(spec, p) if o.op == "keyway_cut" and o.args.get("feature") == "BORE1_SPL")
    assert cut.args["depth"] == 60


def _gear(bs, **hole):
    return {"name": "G1", "part_no": "G-1", "title": "滑移齿轮", "material": "40Cr",
            "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 84}, "thickness": 24},
            "gear": {"module": 2, "teeth": 40, "bore_spline": bs},
            "features": [{"feature": "hole", "name": "BORE", "type": "simple", "size": 32, "positions": [[0, 0]], **hole}]}


def test_gear_bore_spline():
    from cadmcp.adapters.solidworks.compile import compile_part as sw
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.render_svg import render
    spec = PartSpec.model_validate(_gear({}))
    p = resolve_part(spec)
    assert p.gear["spline"]["code"] == "8×32H7×36H10×6H9"
    assert any(pk["name"] == "BORE_SPL" and pk["through"] for pk in p.pockets)  # 建模：贯通多边形型腔
    assert any(o.op == "extrude_cut" and o.args.get("feature") == "BORE_SPL" for o in sw(spec, p))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []
    assert next(d for d in plan.dims if d.ref == "gear_bore").text == "⊓8×32H7×36H10×6H9"
    rows = {r[0]: r[2] for r in plan.gear_table["rows"]}
    assert rows["花键大径"] == "Φ36H10(+0.100/0)"
    assert any(d.ref.startswith("ra:hole:") for d in plan.dims)  # 小径 H7 → 孔壁 Ra
    with pytest.raises(CadError, match="公差"):
        resolve_part(PartSpec.model_validate(_gear({}, tolerance="H8")))

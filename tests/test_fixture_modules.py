"""工装模板：一面两销定位、手动螺旋压板。数值用手算和独立几何复核。"""
import math
import random

import pytest

from cadmcp.errors import CadError
from cadmcp.fixture_calc import clamp_force, diamond_allowance, strap_clamp, two_pin
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.registry import modules

LOCATE = dict(hole1_mm=10, hole1_upper=0.015, hole1_lower=0, hole2_mm=10, hole2_upper=0.015, hole2_lower=0,
              x1=-60, y1=0, x2=60, y2=0, pitch_pm_mm=0.1, hole_depth_mm=12,
              supports=[dict(x=-60, y=40), dict(x=60, y=40), dict(x=0, y=-40)],
              holes_normal_to_locating_face=True, pins_take_process_load=False)
HOLES = dict(hole1_mm=10, hole1_upper=0.015, hole1_lower=0, hole2_mm=10, hole2_upper=0.015, hole2_lower=0,
             pitch_mm=120, pitch_pm_mm=0.1)


def build(workspace, result):
    service = CadService.from_config(None, None, str(workspace))
    service.change_begin("Fixture")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        overlaps = [f for f in item["rules"]["findings"] if f["rule"] in ("D009", "D022", "D023")]
        assert not overlaps, overlaps
    assert not service.interference(result["assembly"]["name"])["interferences"]
    return service


def test_two_pin_hand_calculation():
    # Φ10 g6 = −0.005/−0.014；夹具 ±0.1/3 → 0.033；补偿 0.1+0.033−0.005/2 = 0.1305
    # d₂max = 2·√(5² − 0.1305² − 0.1305×4) = 9.8916，向下取 9.891；h6 公差 0.009
    r = two_pin(**HOLES)
    assert (r["pin1_upper"], r["pin1_lower"], r["x1_min"], r["x1_max"]) == (-0.005, -0.014, 0.005, 0.029)
    assert (r["fixture_pm"], r["need_compensation"], r["land"]) == (0.033, 0.1305, 4)
    assert r["side"] == 8  # 菱形销侧尖宽 B = D − 2（8~20 档）
    assert (r["pin2_upper"], r["pin2_lower"], r["x2_min"]) == (-0.109, -0.118, 0.109)
    assert r["x2_min_textbook"] == pytest.approx(2 * 4 * 0.1305 / 10, abs=1e-4)
    assert r["x2_min"] >= r["x2_min_textbook"]
    assert r["angle_error_deg"] == pytest.approx(math.degrees(math.atan((0.029 + 0.133) / 240)), abs=1e-4)


def test_diamond_pin_really_fits_at_worst_case():
    """不用被测公式：在刃带圆弧上取点，偏移最坏中心距误差后须仍在最小孔内。"""
    for pm in (0.05, 0.1, 0.3):
        r = two_pin(**{**HOLES, "pitch_pm_mm": pm})
        radius, half = r["pin2_max"] / 2, r["land"] / 2
        shift = pm + r["fixture_pm"] - r["x1_min"] / 2
        worst = max(math.hypot(x + shift, math.sqrt(radius ** 2 - x ** 2))
                    for x in (half * i / 200 for i in range(-200, 201)))
        assert worst <= 5 + 1e-9, (pm, worst)
    assert diamond_allowance(10, 10, 4) == pytest.approx(0)


@pytest.mark.parametrize("change,words", [
    ({"pitch_pm_mm": 0.03, "fixture_pm_mm": 0.02}, "一半"),
    ({"hole1_upper": 0, "hole1_lower": 0}, "上偏差须大于下偏差"),
    ({"pitch_pm_mm": 2.0}, "无法补偿"),
    ({"land_mm": 9}, "刃带宽"),
])
def test_two_pin_stops(change, words):
    with pytest.raises(CadError, match=words):
        two_pin(**{**HOLES, **change})


def test_two_pin_method_runs_through_registry():
    out = server.cad_run("method/two-pin-locating", {**HOLES, "round_fit": "f7"})
    assert out["ok"] and out["result"]["pin1_upper"] == -0.013


def test_two_pin_locator_builds(tmp_path):
    result = modules.expand("two-pin-locator", LOCATE, prefix="JG")
    build(tmp_path, result)
    plate, round_pin, diamond, _ = (resolve_part(PartSpec.model_validate(p)) for p in result["parts"])
    holes = {h.name: h for h in plate.holes}
    assert [i.xyz[:2] for i in holes["RoundBore"].instances] == [(-60, 0)]
    assert [i.xyz[:2] for i in holes["DiamondBore"].instances] == [(60, 0)]
    spec = result["parts"][2]["base"]
    assert spec["steps"][2]["diameter_tolerance"] == {"upper": -0.109, "lower": -0.118}
    assert spec["opposed_flats"]["across"] == 4
    assert diamond.shaft_features[0]["normal"] == "x"
    assert diamond.mass_kg < round_pin.mass_kg
    assert result["parts"][0]["tolerances"][2]["value"] == 0.033
    assert [c["id"] for c in result["assembly"]["components"]] == [
        "plate", "pin1", "pin2", "rest1", "rest2", "rest3"]
    assert modules.read("module/two-pin-locator")["entry"]["status"] == "draft"


def test_two_pin_locator_follows_inputs(tmp_path):
    base = modules.expand("two-pin-locator", LOCATE, prefix="JG")
    other = modules.expand("two-pin-locator", {
        **LOCATE, "hole1_mm": 16, "hole2_mm": 16, "hole1_upper": 0.018, "hole2_upper": 0.018, "x1": -90, "y1": -30,
        "x2": 90, "y2": 30, "supports": [dict(x=-90, y=40), dict(x=90, y=90), dict(x=0, y=-90)]}, prefix="JG")
    assert other["selected"]["loc"]["length"] > base["selected"]["loc"]["length"]
    assert other["selected"]["loc"]["press1"] == 16
    angle = other["assembly"]["components"][2]["place"]["rotate"][2]
    assert angle == pytest.approx(math.degrees(math.atan2(60, 180)), abs=1e-3)
    assert other["digest"] != base["digest"]
    build(tmp_path, other)


def test_two_pin_locator_scan():
    rng, passed = random.Random(20261222), 0
    for _ in range(60):
        hole = rng.choice([5, 6, 8, 10, 12, 16, 20, 25, 30])
        x = rng.uniform(20, 200)
        inputs = {**LOCATE, "hole1_mm": hole, "hole2_mm": hole, "hole1_upper": 0.022, "hole2_upper": 0.022,
                  "x1": -x, "x2": x, "pitch_pm_mm": rng.choice([0.05, 0.1, 0.3]),
                  "hole_depth_mm": rng.choice([6, 8, 20]),
                  "supports": [dict(x=-x, y=60), dict(x=x, y=60), dict(x=0, y=-rng.uniform(5, 90))]}
        try:
            result = modules.expand("two-pin-locator", inputs, prefix="R")
        except CadError as exc:
            assert exc.details["reasons"], exc
            continue
        passed += 1
        for part in result["parts"]:
            resolve_part(PartSpec.model_validate(part))
    assert passed >= 30


@pytest.mark.parametrize("change,words", [
    ({"pins_take_process_load": True}, "超出适用范围"),
    ({"holes_normal_to_locating_face": False}, "超出适用范围"),
    ({"hole1_mm": 40}, "超过上限"),
    ({"x1": -10, "x2": 10}, "小于 30"),
    ({"hole_depth_mm": 5}, "低于下限"),
    ({"supports": [dict(x=-60, y=4), dict(x=60, y=40), dict(x=0, y=-40)]}, "净距"),
    ({"supports": [dict(x=-60, y=40), dict(x=0, y=40), dict(x=60, y=40)]}, "共线"),
    ({"cg_x": 0, "cg_y": 80}, "倾翻"),
    ({"cg_x": 0}, "同时给出"),
])
def test_two_pin_locator_stops_with_reason(change, words):
    with pytest.raises(CadError) as error:
        modules.expand("two-pin-locator", {**LOCATE, **change}, prefix="X")
    assert words in error.value.message and error.value.details["reasons"], error.value.message


def test_end_flats_stay_on_last_step():
    spec = dict(name="P", part_no="P-1", title="销", material="45#", base=dict(
        type="shaft", steps=[dict(length=10, diameter=10), dict(length=8, diameter=10)],
        opposed_flats=dict(across=4, offset=10, length=8)))
    part = resolve_part(PartSpec.model_validate(spec))
    full = math.pi * 25 * 18
    segment = 25 * math.acos(0.4) - 2 * math.sqrt(21)
    assert part.mass_kg == pytest.approx((full - 2 * 8 * segment) * 7850e-9, rel=1e-6)
    for offset, length in ((8, 10), (10, 6)):  # 跨到前一段、或不到端面
        spec["base"]["opposed_flats"].update(offset=offset, length=length)
        with pytest.raises(CadError, match="last step"):
            resolve_part(PartSpec.model_validate(spec))


def test_solidworks_cuts_end_flats_normal_to_x():
    """削边销平面法向是 X（扳手平面是 Y）：切除矩形须在 x 两侧。真机未验证。"""
    from cadmcp.adapters.solidworks.compile import compile_part

    result = modules.expand("two-pin-locator", LOCATE, prefix="JG")
    spec = PartSpec.model_validate(result["parts"][2])
    ops = compile_part(spec, resolve_part(spec))
    cuts = [op.args["points"] for op in ops
            if op.op == "sketch_polyline_3d" and op.args["sketch"] == "SK_SpannerFlats"]
    assert sorted((min(p[0] for p in c), max(p[0] for p in c)) for c in cuts) == [(-6, -2), (2, 6)]
    assert all([s * 4.0, 0, 0] in c for s, c in zip((-1, 1), cuts))  # 斜削面交于侧尖 (±B/2, 0)


def test_diamond_pin_has_rhombic_section_with_dimensions():
    from cadmcp import render_svg
    from cadmcp.detailing import plan_part_drawing
    # b=4、B=8、d≈9.89：y0 = √(r² − 2²)，单侧切除面积 = r²·asin(y0/r) − y0·B/2；斜角 atan(2/y0)
    result = modules.expand("two-pin-locator", LOCATE, prefix="JG")
    part = resolve_part(PartSpec.model_validate(result["parts"][2]))
    flats = next(f for f in part.shaft_features if f["kind"] == "opposed_flats")
    r, y0 = flats["d"] / 2, math.sqrt((flats["d"] / 2) ** 2 - 4)
    assert (flats["across"], flats["side"]) == (4, 8)
    assert flats["angle"] == pytest.approx(math.degrees(math.atan(2 / y0)), abs=0.01)
    n = 4000  # 独立数值积分截面面积
    area = 2 * sum(min(math.sqrt(r * r - y * y), 4 - 2 * abs(y) / y0 if abs(y) < y0 else 9)
                   for y in (-r + 2 * r * (k + 0.5) / n for k in range(n))) * 2 * r / n
    assert math.pi * r * r - area == pytest.approx(2 * (r * r * math.asin(y0 / r) - y0 * 4), rel=1e-3)
    plan = plan_part_drawing(DrawingSpec.model_validate(result["drawings"][2]), part)
    svg, rendered = render_svg.render(plan, part)
    texts = {d.ref.rsplit("_", 1)[-1]: d.text for d in plan.dims if d.view == "section"}
    assert (texts["b"], texts["B"], texts["a"]) == ("4", "8", f"{flats['angle']:g}°")
    assert texts["d"].startswith("Φ10") and f"4×{texts['a']}" in svg and "A-A 2:1" in svg
    assert not rendered["crossings"] and not rendered["collisions"]


# ---------------- 手动螺旋压板 ----------------
CLAMP = dict(clamp_force_N=2000, work_height_mm=30, height_tol_mm=0.2, edge_mm=15, retract_mm=12, press_x=0,
             press_y=0, support_x=2, support_y=0, support_d=16, press_point_has_rigid_support=True,
             clamp_force_lifts_part=False, needs_power_clamping=False)


def test_clamp_force_and_lever_hand_calculation():
    # W = 2.5×400/(2×0.3) = 1666.7 N
    assert clamp_force(process_force_N=400, clamps=2, friction_support=0.15,
                       friction_pad=0.15)["clamp_force_N"] == 1666.7
    # a=30、b=40、M10：F = 2000×70/40 = 3500 N，T = 0.25×3500×10/1000 = 8.75 N·m；
    # K=0.15 时 F = 5833.3 N、压紧力 3333.3 N；Z = (25−11)×16²/6 = 597.33，σ = 3333.3×30/597.33 = 167.41
    r = strap_clamp(clamp_force_N=2000, a_mm=30, b_mm=40, size="M10", strap_width_mm=25, strap_thickness_mm=16,
                    slot_width_mm=11)
    assert (r["screw_force_N"], r["heel_force_N"], r["torque_Nm"]) == (3500, 1500, 8.75)
    assert (r["screw_force_max_N"], r["clamp_force_max_N"]) == (5833.3, 3333.3)
    assert r["strap_stress_MPa"] == pytest.approx(167.41, abs=0.01)
    assert r["screw_allow_N"] == pytest.approx(0.7 * 640 * 58)


def test_clamp_force_method():
    out = server.cad_run("method/clamp-force", dict(process_force_N=400, clamps=2, friction_support=0.15,
                                                    friction_pad=0.15))
    assert out["ok"] and out["result"]["clamp_force_N"] == 1666.7


def test_strap_clamp_builds(tmp_path):
    result = modules.expand("strap-clamp", CLAMP, prefix="JG")
    service = CadService.from_config(None, None, str(tmp_path))
    service.change_begin("Clamp")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        assert not [f for f in item["rules"]["findings"] if f["rule"] in ("R002", "R010", "D009", "D022", "D023")]
    # mock 只比包围盒：压板的压块使它的盒子向下多出 3 mm，与支承柱顶重叠；实体并不相交
    hits = service.interference(result["assembly"]["name"])["interferences"]
    assert [(h["a"], h["b"], h["overlap_mm"][2]) for h in hits] == [("heel", "strap", 3.0)]
    boxes = {i.id: i.world_bbox for i in service._get(result["assembly"]["name"]).resolved.instances}
    base_top = boxes["base"].zmax
    assert boxes["strap"].zmin == pytest.approx(base_top + CLAMP["work_height_mm"])  # 压块底 = 压点高度
    assert boxes["heel"].zmax == pytest.approx(boxes["strap"].zmin + 3)  # 支承柱顶 = 压板下面
    # 唯一向下凸出的压块在压点端 8 mm 内，和支承柱水平方向不相交，所以重叠只来自包围盒
    pad_far_x = boxes["strap"].xmin + result["selected"]["clamp"]["pad_l"]
    assert pad_far_x < boxes["heel"].xmin
    assert boxes["washer"].zmin == pytest.approx(boxes["strap"].zmax)
    assert boxes["strap"].xmin == pytest.approx(-4)  # 压块中心在压点上


def test_strap_clamp_follows_inputs_and_direction():
    base = modules.expand("strap-clamp", CLAMP, prefix="JG")["selected"]["clamp"]
    heavy = modules.expand("strap-clamp", {**CLAMP, "clamp_force_N": 4500}, prefix="JG")["selected"]["clamp"]
    assert heavy["width"] * heavy["thickness"] ** 2 > base["width"] * base["thickness"] ** 2  # 夹紧力大则压板更强
    assert heavy["torque_Nm"] > base["torque_Nm"]
    big = modules.expand("strap-clamp", {**CLAMP, "screw": "M12"}, prefix="JG")["selected"]["clamp"]
    assert (big["size"], big["slot"], big["washer"]) == ("M12", 13, 27)
    turned = modules.expand("strap-clamp", {**CLAMP, "angle_deg": 90, "press_x": 100, "support_x": 102,
                                            "support_y": 0}, prefix="JG", )
    heel = turned["assembly"]["components"][1]["place"]["offset"]
    assert heel[:2] == [100, base["a"] + base["b"]]


def test_strap_clamp_scan():
    rng, passed = random.Random(20261222), 0
    for _ in range(80):
        inputs = {**CLAMP, "clamp_force_N": rng.uniform(100, 5000), "work_height_mm": rng.uniform(15, 70),
                  "edge_mm": rng.uniform(0, 40), "retract_mm": rng.uniform(3, 30),
                  "angle_deg": rng.choice([0, 90, -135, 180])}
        try:
            result = modules.expand("strap-clamp", inputs, prefix="R")
        except CadError as exc:
            assert exc.details["reasons"], exc
            continue
        passed += 1
        for part in result["parts"]:
            resolve_part(PartSpec.model_validate(part))
    assert 30 <= passed


@pytest.mark.parametrize("change,words", [
    ({"support_x": 20}, "压点落在支承承压面内"),
    ({"clamp_force_N": 12000}, "超出手动螺旋压板能力"),
    ({"hand_torque_Nm": 3}, "超出手动螺旋压板能力"),
    ({"a_mm": 15}, "垫圈压到工件"),
    ({"b_mm": 10}, "支承柱落进长槽"),
    ({"max_press_N": 2500}, "超过工件受压面允许值"),
    ({"clamp_force_lifts_part": True}, "超出适用范围"),
    ({"needs_power_clamping": True}, "超出适用范围"),
    ({"press_point_has_rigid_support": False}, "超出适用范围"),
    ({"work_height_mm": 90}, "超过上限"),
])
def test_strap_clamp_stops_with_reason(change, words):
    with pytest.raises(CadError) as error:
        modules.expand("strap-clamp", {**CLAMP, **change}, prefix="X")
    assert words in error.value.message and error.value.details["reasons"], error.value.message


def test_strap_drawing_locates_and_sizes_the_slot():
    """车间按图能加工长槽：两端圆心和宽度方向有坐标尺寸，槽宽、全长在引线标注里。"""
    from cadmcp.detailing import plan_part_drawing

    result = modules.expand("strap-clamp", CLAMP, prefix="JG")
    values = result["selected"]["clamp"]
    part = resolve_part(PartSpec.model_validate(result["parts"][2]))
    plan = plan_part_drawing(DrawingSpec.model_validate(result["drawings"][2]), part)
    ordinates = {(d.axis, d.value) for d in plan.dims if d.kind == "ordinate"}
    half = (values["slot_length"] - values["slot"]) / 2
    centers = [values["slot_from_tip"] - half, values["slot_from_tip"] + half]
    assert {("x", c) for c in centers} <= ordinates
    assert ("y", values["width"] / 2) in ordinates
    note = next(d for d in plan.dims if d.ref == "Slot")
    assert note.text == f"长圆槽 宽{values['slot']:g} 全长({values['slot_length']:g})"


@pytest.mark.parametrize("angle,centers,text", [
    (90, [(30, 14), (30, 26)], "长圆槽 宽8 全长(20)"),
    (30, [(30, 20)], "长圆槽 宽8 全长20 方向30°"),
])
def test_through_slot_pocket_dimensions_by_angle(angle, centers, text):
    from cadmcp.detailing import plan_part_drawing

    spec = dict(name="P", part_no="P-1", title="板", material="45#", base=dict(
        type="extrude", thickness=10, profile=dict(shape="rect", width=60, height=40, center=[30, 20])),
        features=[dict(feature="pocket", name="S", depth="through",
                       profile=dict(shape="slot", length=20, width=8, center=[30, 20], angle=angle))])
    plan = plan_part_drawing(DrawingSpec(model="P"), resolve_part(PartSpec.model_validate(spec)))
    ordinates = {(d.axis, d.value) for d in plan.dims if d.kind == "ordinate"}
    assert {(a, v) for c in centers for a, v in zip("xy", c)} <= ordinates
    assert next(d.text for d in plan.dims if d.ref == "S") == text


def test_large_plate_drawing_has_no_leader_through_a_frame():
    """大跨距底板：A3 1:2 上孔的公差框格会压到外形尺寸线，模板改用大图幅。"""
    from cadmcp import render_svg
    from cadmcp.detailing import check_drawing, plan_part_drawing

    x, y = 131.8, 58.4
    inputs = dict(hole1_mm=30, hole1_upper=0.022, hole1_lower=0, hole2_mm=30, hole2_upper=0.022, hole2_lower=0,
                  x1=-x, y1=-y, x2=x, y2=y, pitch_pm_mm=0.05, hole_depth_mm=20, holes_normal_to_locating_face=True,
                  pins_take_process_load=False, supports=[dict(x=-x, y=-y + 60), dict(x=x, y=y + 60), dict(x=0, y=-110)])
    result = modules.expand("two-pin-locator", inputs, prefix="JG")
    part = resolve_part(PartSpec.model_validate(result["parts"][0]))
    plan = plan_part_drawing(DrawingSpec.model_validate(result["drawings"][0]), part)
    _, rendered = render_svg.render(plan, part)
    assert not [f for f in check_drawing(plan, rendered) if f["rule"] in ("D009", "D022", "D023")]


@pytest.mark.parametrize("d,pm,land", [(6, 0.05, 0), (10, 0.1, 0), (10, 0.3, 3), (25, 0.2, 0)])
def test_diamond_pin_just_fits_by_point_sampling(d, pm, land):
    """独立数值法：把削边销截面边界离散成点，逐点判断偏移后是否在孔内，二分出能装入的最大销径。"""
    r = two_pin(**{**HOLES, "hole1_mm": d, "hole2_mm": d, "pitch_pm_mm": pm, "land_mm": land})
    shift, half, hole = pm + r["fixture_pm"] - r["x1_min"] / 2, r["land"] / 2, d / 2

    def fits(diameter):
        radius = diameter / 2
        for k in range(20000):
            a = 2 * math.pi * k / 20000
            x, y = radius * math.cos(a), radius * math.sin(a)
            if abs(x) > half:  # 削去的两侧：刃带端点到侧尖 (±B/2, 0) 的两段直线
                flat = math.sqrt(radius ** 2 - half ** 2)
                y = max(-flat, min(flat, y))
                x = math.copysign(r["side"] / 2 - (r["side"] / 2 - half) * abs(y) / flat, x)
            if math.hypot(abs(x) + shift, y) > hole + 1e-12:
                return False
        return True

    low, high = d / 2, float(d)
    for _ in range(30):
        mid = (low + high) / 2
        low, high = (mid, high) if fits(mid) else (low, mid)
    # pin2_max 向下取整到 0.001：不超过数值极限，且差不到一个取整步长
    assert low - 0.001 - 2e-5 <= r["pin2_max"] <= low + 2e-5, (low, r["pin2_max"])


def test_two_pin_locator_reports_unsupported_on_creo(tmp_path):
    result = modules.expand("two-pin-locator", LOCATE, prefix="JG")
    service = CadService.from_config(None, None, str(tmp_path))
    service.select_target("mock-creo10")
    service.change_begin("Fixture")
    with pytest.raises(CadError, match="不支持轴的对边削平面"):
        service.build(PartSpec.model_validate(result["parts"][2]))

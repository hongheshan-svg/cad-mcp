"""机构模板：条件判定、展开、mock 闭环、反例、随机扫描，以及只加数据目录即可新增机构。"""
import math
import random
import textwrap

import pytest

from cadmcp.design.machine_check import check_machine
from cadmcp.errors import CadError
from cadmcp.expr import evaluate_condition
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.library import Library
from cadmcp.registry import modules

PUSH = dict(stroke_mm=40, thrust_N=150, pressure_MPa=0.5, load_rate=0.5, install_height_mm=250,
            side_load_N=0, needs_guide=False, speed_mm_s=100)
POSTS = dict(passage_width_mm=80, passage_height_mm=60, plate_length_mm=180, plate_width_mm=120, load_N=500,
             safety_factor=2, max_deflection_mm=0.1, screw="M8", load_is_static=True, lateral_load_N=0)


@pytest.mark.parametrize("expr,env,expected", [
    ("a > 1 and b < 2", {"a": 2, "b": 1}, True),
    ("a > 1 and b < 2", {"a": 0}, False),
    ("a > 1 and b < 2", {"a": 2}, None),
    ("a > 1 or b < 2", {"a": 2}, True),
    ("a > 1 or b < 2", {"a": 0}, None),
    ("not flag", {}, None),
    ("not flag", {"flag": False}, True),
    ("kind in ('a', 'b')", {"kind": "b"}, True),
    ("kind not in ['a']", {"kind": "a"}, False),
    ("'钢' in material", {"material": "不锈钢"}, True),
    ("kind == x", {"kind": "a"}, None),
    ("1 < a <= 3", {"a": 3}, True),
    ("1 < a < b", {"a": 0}, False),
    ("a * 2 + min(a, 1) == 5", {"a": 2}, True),
])
def test_condition_three_valued(expr, env, expected):
    assert evaluate_condition(expr, env) is expected


@pytest.mark.parametrize("expr,env", [
    ("a.b > 1", {}), ("__import__('os')", {}), ("False and open('x')", {}), ("a if b else c", {}),
    ("a[0] > 1", {}), ("a is None", {}), ("lambda: 1", {}), ("a >", {}), ("a", {"a": 3}),
    ("a > 'x'", {"a": 1}), ("a == 1", {"a": True}), ("1 / a > 0", {"a": 0}), ("min() > 1", {}),
])
def test_condition_rejects(expr, env):
    with pytest.raises(CadError):
        evaluate_condition(expr, env)


def build(workspace, result):
    service = CadService.from_config(None, None, str(workspace))
    service.change_begin("Module")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    hits = service.interference(result["assembly"]["name"])["interferences"]
    return service, out, hits


def assert_clean(workspace, result):
    service, out, hits = build(workspace, result)
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
    assert not hits
    assert all(d["title_block"]["designer"] == "AI" for d in result["drawings"])
    return out[len(result["parts"])]["summary"]


def parts(result):
    return {p["part_no"][-2:]: resolve_part(PartSpec.model_validate(p)) for p in result["parts"]}


# ISO 15552 安装尺寸（厂家样本两家以上一致），独立于库和模板抄录，用来复算：
# 缸径: (TG, 螺纹, BG, 凸台 B, WH, L8, AM, E)
ISO15552 = {32: (32.5, 6, 16, 30, 26, 94, 22, 47), 40: (38, 6, 16, 35, 30, 105, 24, 54),
            50: (46.5, 8, 16, 40, 37, 106, 32, 65), 63: (56.5, 8, 16, 45, 37, 121, 32, 75)}
BOSS = 4  # 前后定位凸台高
EXAMPLES = {"CYL-SC32x50", "CYL-SC32x100", "CYL-SC40x50"}


def iso_entries():
    return sorted(c for c in Library.default().items if c.startswith("CYL-ISO"))


def test_iso_cylinder_entries_are_self_consistent():
    library = Library.default()
    assert {tuple(map(int, c[7:].split("x"))) for c in iso_entries()} == {
        (d, s) for d in ISO15552 for s in (50, 80, 100, 160, 200)}
    for code in iso_entries():
        bore, stroke = map(int, code[7:].split("x"))
        tg, thread, bg, boss, wh, l8, am, body = ISO15552[bore]
        part, mount = library.get(code), library.items[code]["mount"]
        # 安装面 z=0：缸体在 +z，活塞杆在另一侧（-z），伸出比缩回多一个行程
        assert part.references["CS_Mount"].origin == (0, 0, 0)
        assert part.references["CS_RodEnd"].origin == (0, 0, -wh)
        assert part.references["CS_RodEndExt"].origin == (0, 0, -wh - stroke)
        assert (part.bbox.zmin, part.bbox.zmax) == (-wh - am, l8 + stroke + BOSS)
        assert part.bbox.size[:2] == (body, body)
        # 螺孔：边长 TG 的方形，完全在缸体截面内，且不压到定位凸台
        holes = mount["holes"]["positions"]
        assert sorted(map(tuple, holes)) == sorted((x * tg / 2, y * tg / 2) for x in (-1, 1) for y in (-1, 1))
        for x, y in holes:
            assert max(abs(x), abs(y)) + thread / 2 < body / 2
            assert math.hypot(x, y) - thread / 2 > boss / 2
        assert (mount["screw"], mount["pilot"]) == (f"M{thread}", boss)
        assert part.properties["螺孔深度"] == str(bg)


@pytest.mark.parametrize("change,code", [
    ({}, "CYL-ISO32x50"),
    ({"thrust_N": 300, "install_height_mm": 200}, "CYL-ISO40x50"),
    ({"stroke_mm": 90, "install_height_mm": 600, "thrust_N": 60}, "CYL-ISO32x100"),
    ({"stroke_mm": 160, "install_height_mm": 350, "thrust_N": 450}, "CYL-ISO50x160"),
    ({"stroke_mm": 200, "install_height_mm": 400, "thrust_N": 700}, "CYL-ISO63x200"),
])
def test_pneumatic_push(tmp_path, change, code):
    inputs = {**PUSH, **change}
    result = modules.expand("pneumatic-push", inputs, prefix="PP")
    assert result["selected"]["cyl"]["code"] == code
    bore, stroke = map(int, code[7:].split("x"))
    tg, thread, bg, boss, wh, l8, am, body = ISO15552[bore]
    service, out, hits = build(tmp_path, result)
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        assert not [f for f in item["rules"]["findings"] if f["rule"] == "R006"]
    assert not hits
    built = parts(result)
    base, plate = built["01"], built["02"]
    thickness = plate.bbox.size[2]
    holes = {h.name: h for h in plate.holes}
    # 孔位：4 个过孔呈边长 TG 的方形，让位孔过得去定位凸台，两者之间留得住料
    screws = holes["Cyl_Screw"]
    assert sorted((round(i.xyz[0], 3), round(i.xyz[1], 3)) for i in screws.instances) == sorted(
        (x * tg / 2, y * tg / 2) for x in (-1, 1) for y in (-1, 1))
    pilot = holes["Cyl_Pilot"]
    assert pilot.drill == boss and thickness > BOSS
    assert [i.xyz[:2] for i in pilot.instances] == [(0, 0)]
    assert tg / 2 * math.sqrt(2) - screws.drill / 2 - boss / 2 >= 2
    # 立柱和缸体：缸挂在安装板下面，后端不碰底板，两侧不碰立柱
    posts = holes["Post"]
    pitch = abs(posts.instances[0].xyz[0] - posts.instances[1].xyz[0])
    assert pitch / 2 - 40 / 2 > body / 2
    length = int(result["assembly"]["components"][1]["source"].split("L=")[1])
    mount_face = base.bbox.size[2] + length
    assert mount_face == inputs["install_height_mm"]
    rear = mount_face - (l8 + stroke + BOSS)
    assert rear >= base.bbox.size[2] + 10
    # 活塞杆：安装面以上，缩回时高出板面和钉头，行程只向上
    assert wh - thickness >= thread + 2
    assert stroke >= inputs["stroke_mm"]
    resolved = service._get(result["assembly"]["name"]).resolved
    cylinder = next(i for i in resolved.instances if i.id == "cyl")
    assert cylinder.world_bbox.zmin == pytest.approx(rear)
    assert cylinder.world_bbox.zmax == pytest.approx(mount_face + wh + am)
    assert out[len(result["parts"])]["summary"]["bbox_mm"][2] == pytest.approx(mount_face + wh + am)
    # 螺钉：从板上面拧入前盖，拧入不少于 1d、不超过螺孔深度减余量
    screw = Library.default().get(result["selected"]["cyl_screw"]["code"])
    engagement = -screw.bbox.zmin - thickness
    assert thread <= engagement <= bg - 2
    area = math.pi / 4 * bore ** 2
    assert area * inputs["pressure_MPa"] * inputs["load_rate"] >= inputs["thrust_N"]
    assert result == modules.expand("module/pneumatic-push", inputs, prefix="PP")


def test_pneumatic_push_never_selects_example_cylinders():
    assert EXAMPLES <= set(Library.default().items)
    rng = random.Random(7)
    selected = set()
    for _ in range(200):
        inputs = {**PUSH, "stroke_mm": rng.uniform(1, 200), "thrust_N": rng.uniform(1, 1000),
                  "install_height_mm": 600}
        try:
            selected.add(modules.expand("pneumatic-push", inputs, prefix="X")["selected"]["cyl"]["code"])
        except CadError:
            pass
    assert selected and selected <= set(iso_entries())


@pytest.mark.parametrize("change", [
    {},
    dict(screw="M6", plate_length_mm=120, plate_width_mm=80, passage_width_mm=40, passage_height_mm=45, load_N=50),
    dict(plate_length_mm=500, plate_width_mm=400, passage_height_mm=300, passage_width_mm=350, load_N=2000,
         max_deflection_mm=0.3),
])
def test_four_post_support(tmp_path, change):
    inputs = {**POSTS, **change}
    result = modules.expand("four-post-support", inputs, prefix="FP")
    summary = assert_clean(tmp_path, result)
    built = parts(result)
    plate, post = built["02"], built["03"]
    thickness, height = plate.bbox.size[2], post.bbox.size[2]
    assert summary["bbox_mm"] == [inputs["plate_length_mm"], inputs["plate_width_mm"], height + 2 * thickness]
    assert height >= inputs["passage_height_mm"]
    xs = sorted({i.xyz[0] for i in plate.holes[0].instances})
    assert xs[1] - xs[0] - post.shaft_steps[0][1] >= inputs["passage_width_mm"]
    assert xs[0] - post.shaft_steps[0][1] / 2 >= -inputs["plate_length_mm"] / 2 + 5
    screw = Library.default().get(result["selected"]["fastener"]["code"])
    engagement = -screw.bbox.zmin - (thickness - result["selected"]["hole"]["cbore_depth"])
    assert int(inputs["screw"][1:]) <= engagement <= height / 2


def test_load_changes_plate_thickness():
    thin = modules.expand("four-post-support", POSTS, prefix="A")
    thick = modules.expand("four-post-support", {**POSTS, "load_N": 8000}, prefix="A")
    assert thick["derived"]["total_H"] > thin["derived"]["total_H"]
    assert thick["digest"] != thin["digest"]


@pytest.mark.parametrize("module,base,change,words", [
    ("pneumatic-push", PUSH, {"thrust_N": 900}, ["推力不足", "差"]),
    ("pneumatic-push", PUSH, {"stroke_mm": 230}, ["行程足够", "差 30"]),
    ("pneumatic-push", PUSH, {"stroke_mm": 200, "thrust_N": 800}, ["推力不足"]),
    ("pneumatic-push", PUSH, {"side_load_N": 5}, ["超出适用范围", "side_load_N"]),
    ("pneumatic-push", PUSH, {"needs_guide": True}, ["超出适用范围"]),
    ("pneumatic-push", PUSH, {"pressure_MPa": 1.2}, ["超过上限", "0.9"]),
    ("pneumatic-push", PUSH, {"install_height_mm": 170}, ["缸体后端", "差 3"]),
    ("pneumatic-push", PUSH, {"thrust_N": True}, ["thrust_N"]),
    ("pneumatic-push", PUSH, {"colour": 1}, ["未知输入"]),
    ("four-post-support", POSTS, {"passage_width_mm": 140}, ["通道净宽", "差"]),
    ("four-post-support", POSTS, {"load_N": 90000}, ["仍不够"]),
    ("four-post-support", POSTS, {"lateral_load_N": 1}, ["超出适用范围"]),
    ("four-post-support", POSTS, {"load_is_static": False}, ["超出适用范围"]),
])
def test_stops_with_reason(module, base, change, words):
    with pytest.raises(CadError) as error:
        modules.expand(module, {**base, **change}, prefix="X")
    assert error.value.details["reasons"]
    assert all(w in error.value.message for w in words), error.value.message


def test_missing_input_and_applicability():
    with pytest.raises(CadError, match="load_rate"):
        modules.expand("pneumatic-push", {k: v for k, v in PUSH.items() if k != "load_rate"}, prefix="X")
    assert modules.applicability("pneumatic-push", {})["status"] == "unknown"
    partial = modules.applicability("pneumatic-push", {"needs_guide": True})
    assert partial["status"] == "not_applicable"
    assert {r["result"] for r in partial["conditions"]} == {"不满足", "未知"}
    assert modules.applicability("pneumatic-push", PUSH)["status"] == "applicable"
    assert {e.id for e in modules.entries()} >= {"module/pneumatic-push", "module/four-post-support"}
    assert all(e.status == "draft" for e in modules.entries())
    schema = modules.read("module/pneumatic-push")["input_schema"]
    assert "load_rate" in schema["required"] and schema["additionalProperties"] is False


def random_inputs(module, rng):
    pick = rng.uniform
    if module == "base-plate":
        length, width = rng.randint(100, 900), rng.randint(100, 700)
        groups = [group(round(pick(-0.4, 0.4) * length), round(pick(-0.4, 0.4) * width),
                        rng.choice([0, 40, 90, 150]), rng.choice([0, 30, 80]), rng.choice(["M6", "M8", "M10", "M12"]))
                  for _ in range(rng.randint(1, 3))]
        return dict(length_mm=length, width_mm=width, thickness_mm=rng.choice([10, 16, 20, 25, 30]), holes=groups,
                    load_is_static=rng.random() < 0.95)
    if module == "pneumatic-push":
        return dict(stroke_mm=rng.choice([10, 50, 75, 100, 101, round(pick(1, 240), 1)]),
                    thrust_N=round(pick(1, 900), 1), pressure_MPa=round(pick(0.15, 0.9), 2),
                    load_rate=round(pick(0.1, 0.85), 2), install_height_mm=round(pick(80, 600), 1),
                    side_load_N=rng.choice([0] * 9 + [10]), needs_guide=rng.random() < 0.05,
                    speed_mm_s=rng.choice([0, 100, 500, 800]))
    length, width = rng.randint(60, 600), rng.randint(60, 600)
    return dict(passage_width_mm=max(10, round(length * pick(0.1, 0.8))), passage_height_mm=round(pick(40, 400), 1),
                plate_length_mm=length, plate_width_mm=width, load_N=round(pick(0, 5000)),
                safety_factor=round(pick(1, 4), 1), max_deflection_mm=round(pick(0.02, 1), 3),
                screw=rng.choice(["M6", "M8"]), load_is_static=rng.random() < 0.95,
                lateral_load_N=rng.choice([0] * 9 + [10]))


@pytest.mark.parametrize("module", ["pneumatic-push", "four-post-support", "base-plate"])
def test_random_scan(module):
    rng, passed = random.Random(20261222), 0
    for _ in range(40):
        inputs = random_inputs(module, rng)
        try:
            result = modules.expand(module, inputs, prefix="R")
        except CadError as exc:
            assert exc.details["reasons"], (inputs, exc)
            continue
        passed += 1
        for part in result["parts"]:
            resolve_part(PartSpec.model_validate(part))
        AssemblySpec.model_validate(result["assembly"])
        for drawing in result["drawings"]:
            DrawingSpec.model_validate(drawing)
        assert all(c["passed"] for c in result["checks"])
    assert 5 <= passed < 40


# ---------------- 第三个机构：只写数据目录 ----------------
PIN_PLATE = {
    "module.yaml": """
        entry:
          id: module/two-pin-plate
          title: 双销定位板
          summary: 一块板两个销孔，按工件孔距定位。
          applies_when: ["pin_pitch_mm >= 30"]
          functions: [locate]
          source: 测试临时模板
        inputs:
          - {name: pin_pitch_mm, type: number, unit: mm, min: 10, max: 300, description: 销孔中心距}
          - {name: margin_mm, type: number, unit: mm, min: 10, required: false, default: 20, description: 销孔到板端距离}
        ports:
          - {name: base_face, kind: mounting, ref: plate.MP_Bottom, description: 安装面}
        derived:
          - {name: L, expr: pin_pitch_mm + 2 * margin_mm, unit: mm, description: 板长}
        acceptance: ["销孔中心距 ${pin_pitch_mm} mm"]
        specs: {parts: [plate.yaml], assembly: assembly.yaml, drawings: [drawing.yaml]}
    """,
    "plate.yaml": """
        name: ${prefix}_PinPlate
        part_no: ${prefix}-01
        title: 定位板
        material: "45#"
        surface_treatment: 发黑
        parameters: {L: "${L}", P: "${pin_pitch_mm}"}
        base: {type: extrude, thickness: 12, profile: {shape: rect, width: L, height: 50}}
        features:
          - {feature: hole, name: Pin, type: simple, size: 8, tolerance: H7, positions: [["-P/2", 0], ["P/2", 0]]}
    """,
    "assembly.yaml": """
        name: ${prefix}_Locator
        part_no: ${prefix}-00
        title: 定位组件
        components:
          - {id: plate, source: "part:${prefix}_PinPlate"}
    """,
    "drawing.yaml": "model: ${prefix}_PinPlate\n",
}


def write_module(root, files):
    directory = root / "two-pin-plate"
    directory.mkdir()
    for name, text in files.items():
        (directory / name).write_text(textwrap.dedent(text), encoding="utf-8")
    return directory


def test_new_mechanism_needs_only_a_data_directory(tmp_path):
    write_module(tmp_path, PIN_PLATE)
    roots = [modules.ModuleRoot(tmp_path)]
    assert [e.id for e in modules.entries(roots)] == ["module/two-pin-plate"]
    modules.configure_roots(roots)
    try:
        assert "module/two-pin-plate" in {e.id for e in modules.entries()}
        assert modules.read("module/two-pin-plate")["input_schema"]["required"] == ["pin_pitch_mm"]
        result = modules.expand("two-pin-plate", {"pin_pitch_mm": 90}, prefix="TP")
    finally:
        modules.configure_roots()
    assert any("margin_mm" in a and "默认" in a for a in result["assumptions"])
    assert assert_clean(tmp_path / "ws", result)["bbox_mm"] == [130, 50, 12]


def test_untrusted_sizing_and_bad_directories(tmp_path):
    directory = write_module(tmp_path, PIN_PLATE)
    text = (directory / "module.yaml").read_text(encoding="utf-8")
    (directory / "module.yaml").write_text(
        text + "select:\n  - {name: s, func: 'sizing:pick', args: {}}\n", encoding="utf-8")
    (directory / "sizing.py").write_text("def pick(library):\n    return {'n': 1}\n", encoding="utf-8")
    inputs = {"pin_pitch_mm": 90}
    with pytest.raises(CadError, match="受信"):
        modules.expand("two-pin-plate", inputs, prefix="TP", roots=[modules.ModuleRoot(tmp_path)])
    trusted = [modules.ModuleRoot(tmp_path, trusted=True)]
    assert modules.expand("two-pin-plate", inputs, prefix="TP", roots=trusted)["selected"] == {"s": {"n": 1}}
    (directory / "module.yaml").write_text(text + "surprise: 1\n", encoding="utf-8")
    with pytest.raises(CadError, match="surprise"):
        modules.entries(trusted)
    (directory / "module.yaml").write_text(text.replace("plate.yaml", "../plate.yaml"), encoding="utf-8")
    with pytest.raises(CadError, match="inside the module"):
        modules.expand("two-pin-plate", inputs, prefix="TP", roots=trusted)


# ---------------- 总装几何 ----------------
def group(x, y, pitch_x, pitch_y, screw):
    return dict(center_x=x, center_y=y, pitch_x=pitch_x, pitch_y=pitch_y, screw=screw)


BASE = dict(length_mm=500, width_mm=300, thickness_mm=20, load_is_static=True,
            holes=[group(-100, 0, 160, 80, "M8")])


def column(matrix, k):
    return [matrix[i][k] for i in range(3)]


def test_old_format_template_is_unchanged(tmp_path):
    write_module(tmp_path, PIN_PLATE)
    result = modules.expand("two-pin-plate", {"pin_pitch_mm": 90}, prefix="TP", roots=[modules.ModuleRoot(tmp_path)])
    # 改动前的代码对同一模板、同一输入给出的摘要
    assert result["digest"] == "f970fd0b91bcfe0941ecc65293b18049d3bbb3f114244b8e94d8986f5179cb29"
    assert result["ports"] == [dict(name="base_face", kind="mounting", ref="plate.MP_Bottom", description="安装面")]
    assert "adjust" not in result and result["motions"] == {} and result["action_points"] == {}
    frame = result["frames"]["base_face"]
    assert (column(frame["matrix"], 2), frame["dof"], frame["capacity"], frame["moves_with"]) == (
        [0, 0, -1], "planar", "one", None)
    assert [(leaf["path"], leaf["solid_is_box"]) for leaf in result["leaves"]] == [("plate", False)]


def test_push_reference_geometry():
    inputs = {**PUSH, "install_height_mm": 200}
    result = modules.expand("pneumatic-push", inputs, prefix="PP")
    assert result["selected"]["cyl"]["code"] == "CYL-ISO32x50"
    rod = result["frames"]["rod_end"]
    assert column(rod["matrix"], 3) == [0, 0, 226] and column(rod["matrix"], 2) == [0, 0, 1]
    assert column(rod["matrix"], 0) == [1, 0, 0]
    assert (rod["moves_with"], rod["dof"], rod["capacity"]) == ("rod", "fixed", "one")
    assert result["motions"]["rod"] == dict(axis=[0, 0, 1], travel_mm=50, default="retracted", section_mm=12,
                                            tip_mm=22, states={"retracted": 0, "required": 0.8, "extended": 1})
    push = result["action_points"]["push"]
    assert push["matrix"] == rod["matrix"] and push["moves_with"] == "rod"
    base = result["frames"]["base_face"]
    assert column(base["matrix"], 3) == [0, 0, 0] and column(base["matrix"], 2) == [0, 0, -1]
    assert base["surface_mm"] == [270, 180]
    assert sorted(tuple(h["axis_origin"]) for h in base["holes"]) == sorted(
        (x, y, 0) for x in (-115, 115) for y in (-70, 70))
    assert {(h["screw"], h["kind"]) for h in base["holes"]} == {("M8", "counterbore")}

    leaves = {leaf["path"]: leaf for leaf in result["leaves"]}
    heads = {f"{c}/Post[{i}]" for c in ("base", "plate") for i in (1, 2)} | {f"plate/Cyl_Screw[{i}]" for i in (1, 2, 3, 4)}
    assert set(leaves) == {"base", "postL", "postR", "plate", "cyl", "cyl#rod"} | heads
    assert not any(leaf["solid_is_box"] for leaf in leaves.values())
    assert [p for p, leaf in leaves.items() if leaf["moves_with"]] == ["cyl#rod"]

    def world_z(leaf):
        box, m = leaf["bbox"], leaf["matrix"]
        return sorted(m[2][3] + m[2][2] * z for z in box[4:])

    # 缸体：后端 200-94-50-4=52 到前端凸台 204；杆：缩回时露出到螺纹端 248，向缸内多取一个行程
    assert world_z(leaves["cyl"]) == [52, 204]
    assert world_z(leaves["cyl#rod"]) == [154, 248]
    assert leaves["cyl#rod"]["bbox"][:4] == [-6, 6, -6, 6]


def test_four_post_reference_frames():
    result = modules.expand("four-post-support", POSTS, prefix="FP")
    assert result["derived"]["total_H"] == 90  # 60 + 2×15
    for name, z, normal in (("base_face", 0, [0, 0, -1]), ("top_face", 90, [0, 0, 1])):
        frame = result["frames"][name]
        assert column(frame["matrix"], 3) == [0, 0, z] and column(frame["matrix"], 2) == normal
        assert frame["dof"] == "planar" and frame["holes"] == []
    assert result["frames"]["base_face"]["surface_mm"] == [180, 120]
    assert result["action_points"]["support"]["matrix"] == result["frames"]["top_face"]["matrix"]


def machine(z, x=0, states=("home", "out")):
    """气缸直推旁边放一块薄板，按缩回、伸出两个状态做整机包络检查。"""
    result = modules.expand("pneumatic-push", {**PUSH, "install_height_mm": 200}, prefix="PP")
    plate = dict(path="sheet", bbox=[-3, 3, -3, 3, 0, 1], matrix=None, solid_is_box=True, moves_with=None)
    identity = [[float(i == j) for j in range(4)] for i in range(4)]
    at = [row[:] for row in identity]
    at[0][3], at[2][3] = x, z
    settings = {"home": {}, "out": {"PP": "extended"}}
    findings, _ = check_machine(
        dict(states=[dict(id=s, set=settings[s]) for s in states]),
        {s: {"PP": identity, "Other": at} for s in states},
        {"PP": {k: result[k] for k in ("leaves", "motions", "action_points")},
         "Other": dict(leaves=[plate], motions={}, action_points={})}, {})
    return [f for f in findings if "Other/sheet" in f["message"]]


@pytest.mark.parametrize("z", [205, 225, 249, 270, 297])
@pytest.mark.parametrize("states", [("home", "out"), ("out",)])
def test_machine_check_sees_extended_rod(z, states):
    # 204..298 是伸出后露出的整段杆，任一高度的薄件都不能漏
    found = machine(z, states=states)
    assert found and {f["level"] for f in found} <= {"pending", "error"}, found


def test_machine_check_rod_envelope_is_not_the_whole_cylinder():
    assert machine(299) == []
    assert machine(270, x=12) == []
    assert machine(270, states=("home",)) == []


def test_base_plate_schema():
    data = modules.read("base-plate")
    schema = data["input_schema"]["properties"]["holes"]
    assert (schema["type"], schema["minItems"], schema["maxItems"]) == ("array", 1, 24)
    assert schema["items"]["additionalProperties"] is False
    assert set(schema["items"]["required"]) == {"center_x", "center_y", "pitch_x", "pitch_y", "screw"}
    assert data["entry"]["status"] == "draft"
    assert modules.read("pneumatic-push")["motions"][0]["from"] == "cyl.CS_RodEnd"


@pytest.mark.parametrize("change", [
    {},
    dict(length_mm=270, width_mm=180, thickness_mm=25, frame_screw="M8", frame_inset_mm=15,
         holes=[group(0, 0, 160, 90, "M8")]),
    dict(length_mm=800, width_mm=500, thickness_mm=25, frame_screw="M12", frame_inset_mm=30,
         holes=[group(-200, 50, 230, 140, "M10"), group(150, -60, 0, 100, "M6"), group(250, 120, 0, 0, "M12")]),
])
def test_base_plate(tmp_path, change):
    inputs = {**BASE, **change}
    result = modules.expand("base-plate", inputs, prefix="BP")
    summary = assert_clean(tmp_path, result)
    length, width, thickness = (inputs[k] for k in ("length_mm", "width_mm", "thickness_mm"))
    assert summary["bbox_mm"] == [length, width, thickness]
    expected = set()
    for g in inputs["holes"]:
        for x in {g["center_x"] - g["pitch_x"] / 2, g["center_x"] + g["pitch_x"] / 2}:
            for y in {g["center_y"] - g["pitch_y"] / 2, g["center_y"] + g["pitch_y"] / 2}:
                expected.add((x, y, thickness, g["screw"], "tapped"))
    top = result["frames"]["top_face"]
    assert {(*h["axis_origin"], h["screw"], h["kind"]) for h in top["holes"]} == expected
    assert (top["capacity"], top["dof"], column(top["matrix"], 3), column(top["matrix"], 2)) == (
        "many", "planar", [0, 0, thickness], [0, 0, 1])
    under = result["frames"]["frame_face"]
    inset, screw = inputs.get("frame_inset_mm", 20), inputs.get("frame_screw", "M10")
    assert {(*h["axis_origin"], h["screw"]) for h in under["holes"]} == {
        (sx * (length / 2 - inset), sy * (width / 2 - inset), 0, screw) for sx in (-1, 1) for sy in (-1, 1)}
    assert under["surface_mm"] == [length, width] and column(under["matrix"], 2) == [0, 0, -1]
    assert result == modules.expand("base-plate", inputs, prefix="BP")


def test_solid_box_is_only_a_plain_block():
    plain = dict(name="B", part_no="B-1", title="块", material="Q235", surface_treatment="发黑",
                 base=dict(type="extrude", thickness=10, profile=dict(shape="rect", width=20, height=30)))
    rounded = {**plain, "name": "R", "part_no": "R-1", "base": dict(
        type="extrude", thickness=10, profile=dict(shape="rect", width=20, height=30, corner_radius=3))}
    holed = {**plain, "name": "H", "part_no": "H-1",
             "features": [dict(feature="hole", name="A", type="simple", size=5, positions=[[0, 0]])]}
    assembly = dict(name="A", part_no="A-0", title="组件", components=[
        dict(id="block", source="part:B"), dict(id="round", source="part:R"), dict(id="hole", source="part:H"),
        dict(id="profile", source="lib:PRF-4040?L=100")])
    out = modules.assembly_geometry(Library.default(), [plain, rounded, holed], assembly)
    assert {leaf["path"]: leaf["solid_is_box"] for leaf in out["leaves"]} == {
        "block": True, "round": False, "hole": False, "profile": False}


def test_parts_mounted_on_the_rod_move_with_it():
    block = dict(name="B", part_no="B-1", title="块", material="Q235", surface_treatment="发黑",
                 base=dict(type="extrude", thickness=10, profile=dict(shape="rect", width=20, height=30)))
    assembly = dict(name="A", part_no="A-0", title="组件", components=[
        dict(id="cyl", source="lib:CYL-ISO32x50"),
        dict(id="head", source="part:B", place=dict(to="cyl.CS_RodEnd")),
        dict(id="cap", source="part:B", place=dict(to="head.CS_Origin"))])
    motion = {"name": "rod", "from": "cyl.CS_RodEnd", "to": "cyl.CS_RodEndExt", "states": {"a": 0, "b": 1},
              "default": "a", "section_mm": 12, "tip_mm": 22}
    out = modules.assembly_geometry(Library.default(), [block], assembly, motions=[motion])
    assert {leaf["path"]: leaf["moves_with"] for leaf in out["leaves"]} == {
        "cyl": None, "head": "rod", "cap": "rod", "cyl#rod": "rod"}
    port = dict(name="p", kind="output", ref="cap.CS_Origin", description="端面")
    with pytest.raises(CadError, match="moves_with"):
        modules.assembly_geometry(Library.default(), [block], assembly, [port], [motion])


GOOD_MOTION = {"name": "rod", "from": "cyl.CS_RodEnd", "to": "cyl.CS_RodEndExt", "states": {"in": 0, "out": 1},
               "default": "in", "section_mm": 12, "tip_mm": 22}
GOOD_PORT = dict(name="p", kind="output", ref="cyl.CS_RodEnd", description="杆端", moves_with="rod")
GOOD_POINT = dict(name="a", ref="cyl.CS_RodEnd", moves_with="rod", function="push")


@pytest.mark.parametrize("ports,motions,points,field", [
    ([{**GOOD_PORT, "ref": "nope.CS_RodEnd"}], [GOOD_MOTION], [], "ports[0].ref"),
    ([{**GOOD_PORT, "ref": "cyl.CS_Nope"}], [GOOD_MOTION], [], "ports[0].ref"),
    ([{**GOOD_PORT, "ref": "cyl.CS_RodEndExt"}], [GOOD_MOTION], [], "ports[0].ref"),
    ([{**GOOD_PORT, "normal": [0, 0, 0]}], [GOOD_MOTION], [], "normal"),
    ([{**GOOD_PORT, "normal": [0, 0]}], [GOOD_MOTION], [], "normal"),
    ([{**GOOD_PORT, "normal": [0, 0, float("nan")]}], [GOOD_MOTION], [], "normal"),
    ([{**GOOD_PORT, "dof": "free"}], [GOOD_MOTION], [], "dof"),
    ([{**GOOD_PORT, "capacity": "two"}], [GOOD_MOTION], [], "capacity"),
    ([{**GOOD_PORT, "moves_with": "arm"}], [GOOD_MOTION], [], "moves_with"),
    ([{**GOOD_PORT, "surface_mm": [10]}], [GOOD_MOTION], [], "surface_mm"),
    ([{**GOOD_PORT, "surface_mm": [10, -1]}], [GOOD_MOTION], [], "surface_mm[1]"),
    ([{**GOOD_PORT, "holes": {"component": "cyl", "feature": "A", "screw": "M6"}}], [GOOD_MOTION], [], "component"),
    ([], [{**GOOD_MOTION, "from": "cyl.CS_Nope"}], [], "motions[0].from"),
    ([], [{**GOOD_MOTION, "to": "cyl.CS_Nope"}], [], "motions[0].to"),
    ([], [{**GOOD_MOTION, "to": "cyl.CS_RodEnd"}], [], "to"),
    ([], [{**GOOD_MOTION, "to": "other.CS_RodEndExt"}], [], "to"),
    ([], [{**GOOD_MOTION, "states": {"in": 0, "out": 1.5}}], [], "states"),
    ([], [{**GOOD_MOTION, "states": {"in": -0.1}}], [], "states"),
    ([], [{**GOOD_MOTION, "default": "up"}], [], "default"),
    ([], [{**GOOD_MOTION, "kind": "rotary"}], [], "kind"),
    ([], [{k: v for k, v in GOOD_MOTION.items() if k != "tip_mm"}], [], "tip_mm"),
    ([], [{k: v for k, v in GOOD_MOTION.items() if k not in ("tip_mm", "section_mm")}], [], "section_mm"),
    ([], [{**GOOD_MOTION, "tip_mm": 10}], [], "tip_mm"),
    ([], [{**GOOD_MOTION, "section_mm": "wide"}], [], "section_mm"),
    ([], [GOOD_MOTION, GOOD_MOTION], [], "motions[1].name"),
    ([], [GOOD_MOTION], [{**GOOD_POINT, "ref": "cyl.CS_Nope"}], "action_points[0].ref"),
    ([], [GOOD_MOTION], [{**GOOD_POINT, "moves_with": "arm"}], "moves_with"),
    ([], [GOOD_MOTION], [{**GOOD_POINT, "normal": [0, 0, 0]}], "normal"),
])
def test_invalid_geometry_declarations(ports, motions, points, field):
    assembly = dict(name="A", part_no="A-0", title="组件", components=[
        dict(id="cyl", source="lib:CYL-ISO32x50"), dict(id="other", source="lib:PRF-4040?L=100")])
    with pytest.raises(CadError) as error:
        modules.assembly_geometry(Library.default(), [], assembly, ports, motions, points)
    assert error.value.code == "SPEC_INVALID" and field in error.value.message, error.value.message


@pytest.mark.parametrize("extra,field", [
    ("motions:\n  - {name: m, from: plate.CS_Origin, to: plate.CS_B, states: {a: 2}, default: a}\n", "states"),
    ("motions:\n  - {name: m, from: plate.CS_Origin, to: plate.CS_B, states: {a: 0}, default: b}\n", "default"),
    ("action_points:\n  - {name: a, ref: plate.MP_Top, function: f, moves_with: none}\n", "moves_with"),
    ("action_points:\n  - {name: a, ref: plate.MP_Top, function: f, normal: [0, 0, 0]}\n", "normal"),
    ("action_points:\n  - {name: a, ref: plate.MP_Nope, function: f}\n", "action_points[0].ref"),
    ("adjust:\n  - {port: nope, axes: [x], range_mm: 1}\n", "adjust.port"),
    ("adjust:\n  - {port: base_face, axes: [q], range_mm: 1}\n", "axes"),
    ("adjust:\n  - {port: base_face, axes: [x], range_mm: 0}\n", "range_mm"),
])
def test_invalid_module_fields(tmp_path, extra, field):
    directory = write_module(tmp_path, PIN_PLATE)
    with open(directory / "module.yaml", "a", encoding="utf-8") as file:
        file.write(extra)
    with pytest.raises(CadError) as error:
        modules.expand("two-pin-plate", {"pin_pitch_mm": 90}, prefix="TP", roots=[modules.ModuleRoot(tmp_path)])
    assert error.value.code == "SPEC_INVALID" and field in error.value.message, error.value.message


def test_adjust_is_passed_through_and_digested(tmp_path):
    directory = write_module(tmp_path, PIN_PLATE)
    roots = [modules.ModuleRoot(tmp_path)]
    before = modules.expand("two-pin-plate", {"pin_pitch_mm": 90}, prefix="TP", roots=roots)
    with open(directory / "module.yaml", "a", encoding="utf-8") as file:
        file.write("adjust:\n  - {port: base_face, axes: [x, y], range_mm: 2}\n")
    after = modules.expand("two-pin-plate", {"pin_pitch_mm": 90}, prefix="TP", roots=roots)
    assert after["adjust"] == [dict(port="base_face", axes=["x", "y"], range_mm=2)]
    assert after["digest"] != before["digest"]


@pytest.mark.parametrize("change,words", [
    ({"holes": [group(-235, 0, 40, 40, "M8")]}, ["holes[0]", "边距不足", "差"]),
    ({"holes": [group(0, 0, 8, 0, "M8")]}, ["间壁厚", "需 2 mm", "差 2.00"]),
    ({"holes": [group(0, 0, 40, 40, "M8"), group(0, 0, 40, 40, "M6")]}, ["holes[0]", "holes[1]", "差"]),
    ({"holes": [group(-230, -130, 0, 0, "M6")]}, ["固定孔", "间壁厚", "差"]),
    ({"thickness_mm": 12, "holes": [group(0, 0, 40, 40, "M12")]}, ["螺纹深度不足", "差 1.5"]),
    ({"thickness_mm": 14}, ["沉孔深", "差 2 mm"]),
    ({"frame_inset_mm": 10}, ["固定孔", "边距不足", "差 4.00"]),
    ({"holes": []}, ["至少 1 项"]),
    ({"holes": "M8"}, ["应为数组"]),
    ({"holes": [group(0, 0, 40, 40, "M8x1")]}, ["holes[0].screw"]),
    ({"holes": [group(0, 0, -1, 40, "M8")]}, ["holes[0].pitch_x", "低于下限"]),
    ({"holes": [{**group(0, 0, 40, 40, "M8"), "depth": 5}]}, ["holes[0]", "恰好"]),
    ({"holes": [{"screw": "M8"}]}, ["holes[0]", "恰好"]),
    ({"load_is_static": False}, ["超出适用范围"]),
])
def test_base_plate_stops_with_reason(change, words):
    with pytest.raises(CadError) as error:
        modules.expand("base-plate", {**BASE, **change}, prefix="X")
    assert all(w in error.value.message for w in words), error.value.message


# ---------------- 气缸推头 rod-pusher ----------------
PUSHER = dict(cylinder="CYL-ISO32x50", load_is_centered=True, load_is_static=True)
# 独立于库和模板抄录，用来复算：缸径 → (杆端螺纹大径, 螺距, 钻头, AM, 薄螺母对边, 厚)
ROD_END = {32: (10, 1.25, 8.8, 22, 17, 5), 40: (12, 1.25, 10.8, 24, 19, 6),
           50: (16, 1.5, 14.5, 32, 24, 8), 63: (16, 1.5, 14.5, 32, 24, 8)}
WRENCH = (17, 19, 22, 24, 27, 30, 32, 36, 41, 46, 50, 55)


def check_pusher(result, bore, top_screw):
    d, pitch, drill, am, nut_s, nut_m = ROD_END[bore]
    head = parts(result)["01"]
    holes = {h.name: h for h in head.holes}
    rod = holes["RodThread"]
    side, height = head.bbox.size[0], head.bbox.size[2]
    assert head.bbox.size[1] == side and side in WRENCH and side >= nut_s
    assert (rod.nominal, rod.drill, rod.face) == (d, drill, "bottom")
    assert rod.size_label == f"M{d}×{pitch:g}" and f"M{d}×{pitch:g}-6H" in rod.callout
    assert am + 2 <= rod.thread_depth < rod.depth  # 杆端全部拧入也不顶死，底孔深过螺纹
    assert rod.depth - rod.thread_depth >= max(0.5 * d, 3 * pitch)
    assert am - nut_m >= d  # 旋合长度
    assert (side - d) / 2 >= max(4, 0.5 * d)
    assert height - rod.depth - drill / 2 / math.tan(math.radians(59)) >= max(4, 0.5 * d) - 1e-9
    top = result["frames"]["top_face"]
    if top_screw == "none":
        assert set(holes) == {"RodThread"} and top["holes"] == []
    else:
        tap = holes["TopTap"]
        tn = float(top_screw[1:])
        xs = sorted({i.xyz[0] for i in tap.instances})
        assert len(tap.instances) == 4 and tap.thread_depth == 2 * tn
        assert xs[1] - xs[0] - tn >= 2 and side / 2 - xs[1] - tn / 2 >= max(2, 0.5 * tn)
        assert math.hypot(xs[1], xs[1]) - tn / 2 - d / 2 >= 2  # 与中心螺纹孔不相碰
        assert {h["screw"] for h in top["holes"]} == {top_screw} and len(top["holes"]) == 4
    socket = result["frames"]["rod_socket"]
    assert socket["thread"] == f"M{d}×{pitch:g}" and socket["dof"] == "fixed"
    assert column(socket["matrix"], 3) == [0, 0, -nut_m] and column(socket["matrix"], 2) == [0, 0, -1]
    assert result["assembly"]["bom_extras"][0]["source"] == f"lib:NUT-M{d}x{pitch:g}-thin"
    nut = Library.default().get(f"NUT-M{d}x{pitch:g}-thin")
    assert (nut.bbox.size[1], nut.bbox.size[2]) == (nut_s, nut_m)


@pytest.mark.parametrize("bore", ROD_END)
@pytest.mark.parametrize("top_screw", ["none", "M4", "M8"])
def test_rod_pusher(tmp_path, bore, top_screw):
    result = modules.expand("rod-pusher", {**PUSHER, "cylinder": f"CYL-ISO{bore}x80", "top_screw": top_screw},
                            prefix="RH")
    assert_clean(tmp_path, result)
    check_pusher(result, bore, top_screw)


def test_rod_pusher_is_draft_and_compatible_with_push():
    data = modules.read("module/rod-pusher")
    assert data["entry"]["status"] == "draft"
    assert "cylinder" in data["input_schema"]["required"]
    assert not {"thread", "thread_length"} & set(data["input_schema"]["properties"])
    kinds = {p["name"]: p["kind"] for p in data["ports"]}
    assert (kinds["rod_socket"], kinds["top_face"]) == ("mounting", "output")
    assert {p["name"]: p["kind"] for p in modules.read("pneumatic-push")["ports"]}["rod_end"] == "output"


def short_rod_library(am):
    items = [dict(item) for item in Library.default().items.values()]
    cylinder = next(i for i in items if i["code"] == "CYL-ISO32x50")
    cylinder["bbox"] = [*cylinder["bbox"][:4], -26 - am, cylinder["bbox"][5]]
    return Library(items)


@pytest.mark.parametrize("change,library,words", [
    ({}, short_rod_library(12), ["杆端螺纹旋合长度", "差 3"]),
    ({"min_engagement_d": 2}, None, ["杆端螺纹旋合长度", "差 3"]),
    ({"side_mm": 19}, None, ["壁厚不够", "差 1"]),
    ({"top_screw": "M8", "top_pitch_mm": 9}, None, ["间壁厚不足"]),
    ({"top_pitch_mm": 20}, None, ["top_screw"]),
    ({"cylinder": "CYL-SC32x50"}, None, ["尺寸核对"]),
    ({"cylinder": "CYL-NONE"}, None, ["尺寸核对"]),
    ({"load_is_centered": False}, None, ["超出适用范围", "load_is_centered"]),
])
def test_rod_pusher_stops_with_reason(change, library, words):
    with pytest.raises(CadError) as error:
        modules.expand("rod-pusher", {**PUSHER, **change}, prefix="X", library=library)
    assert error.value.details["reasons"]
    assert all(w in error.value.message for w in words), error.value.message


def test_rod_pusher_scan():
    rng, passed = random.Random(20261222), 0
    for _ in range(80):
        inputs = {**PUSHER, "cylinder": rng.choice(iso_entries()),
                  "top_screw": rng.choice(["none", "M4", "M5", "M6", "M8"]),
                  "side_mm": rng.choice([0] * 3 + [round(rng.uniform(17, 55), 1)])}
        try:
            result = modules.expand("rod-pusher", inputs, prefix="R")
        except CadError as exc:
            assert exc.details["reasons"] and "壁厚" in exc.message, (inputs, exc)
            continue
        passed += 1
        if not inputs["side_mm"]:
            check_pusher(result, int(inputs["cylinder"][7:9]), inputs["top_screw"])
    assert 40 <= passed < 80


# ---------------- 四柱支架：固定孔和中央连接孔 ----------------
def test_four_post_without_extra_holes_is_unchanged():
    result = modules.expand("four-post-support", POSTS, prefix="FP")
    assert [f["name"] for f in result["parts"][0]["features"]] == ["PostHole"]
    assert result["assumptions"][-1] == "支架固定到机架的孔未设计" and "extra" not in result["selected"]
    assert "holes" not in result["ports"][0] and result["frames"]["base_face"]["holes"] == []
    assert result["ports"][0]["description"] == "底板下面（本模板未设计固定到机架的孔）"


@pytest.mark.parametrize("change", [
    dict(fix_screw="M6"),
    dict(fix_screw="M8", fix_hole="clearance"),
    dict(mount_screw="M8", mount_pitch_mm=17),
    dict(fix_screw="M6", mount_screw="M6", mount_pitch_mm=30),
])
def test_four_post_extra_holes(tmp_path, change):
    result = modules.expand("four-post-support", {**POSTS, **change}, prefix="FP")
    assert_clean(tmp_path, result)
    bottom = parts(result)["01"]
    holes = {h.name: h for h in bottom.holes}
    post_d, inset = result["derived"]["post_D"], result["derived"]["inset"]
    posts = [(sx * (180 / 2 - inset), sy * (120 / 2 - inset)) for sx in (-1, 1) for sy in (-1, 1)]
    post_recess = {6: 11, 8: 15}[int(POSTS["screw"][1:])]
    expected = []
    for name, key, kind in (("FrameFix", "fix_screw", change.get("fix_hole", "counterbore")),
                            ("Mount", "mount_screw", "counterbore")):
        if key not in change:
            assert name not in holes
            continue
        hole, screw = holes[name], change[key]
        d = int(screw[1:])
        cbore, depth, clear = {6: (11, 6.8, 6.6), 8: (15, 9, 9)}[d]
        assert (hole.type, hole.face, len(hole.instances)) == (kind, "top", 4)
        for i in hole.instances:
            x, y = i.xyz[:2]
            assert min(90 - abs(x), 60 - abs(y)) - cbore / 2 >= max(2, d / 2)  # 边距
            gap = min(math.dist((x, y), p) for p in posts)
            assert gap - (post_d + cbore) / 2 >= 1  # 钉头让开立柱
            assert gap - (post_recess + (cbore if kind == "counterbore" else clear)) / 2 >= 2  # 让开立柱螺钉
        if kind == "counterbore":
            assert bottom.bbox.size[2] - depth >= d / 2
        expected += [(screw, kind)] * 4
    assert sorted((h["screw"], h["kind"]) for h in result["frames"]["base_face"]["holes"]) == sorted(expected)
    assert not any("未设计固定" in p["description"] or "孔未设计" in p["description"] for p in result["ports"])
    assert "支架固定到机架的孔未设计" not in result["assumptions"]


@pytest.mark.parametrize("change,words", [
    (dict(fix_screw="M6", fix_offset_mm=8), ["与立柱螺钉沉孔相碰"]),
    (dict(fix_screw="M6", fix_offset_mm=18), ["钉头与立柱相碰"]),
    (dict(fix_screw="M10", plate_width_mm=80, passage_width_mm=40), ["固定孔"]),
    (dict(mount_screw="M8", mount_pitch_mm=16), ["间壁厚"]),
    (dict(mount_screw="M6", mount_pitch_mm=120), ["中央连接孔"]),
    (dict(mount_screw="M6"), ["须同时给出"]),
    (dict(fix_hole="clearance"), ["没有 fix_screw"]),
])
def test_four_post_extra_holes_stop(change, words):
    with pytest.raises(CadError) as error:
        modules.expand("four-post-support", {**POSTS, **change}, prefix="X")
    assert all(w in error.value.message for w in words), error.value.message


def test_four_post_extra_holes_scan(tmp_path):
    rng, passed = random.Random(20261222), 0
    for index in range(60):
        pitch = rng.choice([14, 16, 17, 20, 30, 60])
        inputs = {**random_inputs("four-post-support", rng), "load_is_static": True, "lateral_load_N": 0,
                  "fix_screw": rng.choice(["M6", "M8", "M10"]), "fix_hole": rng.choice(["counterbore", "clearance"]),
                  **({"mount_screw": rng.choice(["M4", "M6", "M8"]), "mount_pitch_mm": pitch}
                     if rng.random() < 0.6 else {})}
        try:
            result = modules.expand("four-post-support", inputs, prefix="R")
        except CadError as exc:
            assert exc.details["reasons"], (inputs, exc)
            continue
        passed += 1
        assert_clean(tmp_path / str(index), result)
    assert passed >= 8


@pytest.mark.parametrize("change,thickness,screw", [
    # 沉孔深 M6 6.8、M8 9、M10 11；余厚须 ≥ d/2，所以 M8 至少 15 厚、M10 沉孔固定至少 20 厚
    ({}, 15, "SHCS-M8x16"),
    (dict(screw="M6"), 12, "SHCS-M6x12"),
    (dict(screw="M6", fix_screw="M8"), 15, "SHCS-M6x16"),
    (dict(fix_screw="M10"), 20, "SHCS-M8x20"),
    (dict(fix_screw="M10", fix_hole="clearance"), 15, "SHCS-M8x16"),
])
def test_four_post_counterbore_floor(change, thickness, screw):
    result = modules.expand("four-post-support", {**POSTS, **change}, prefix="FP")
    assert (result["selected"]["plate"]["T"], result["selected"]["fastener"]["code"]) == (thickness, screw)


# ---------------- 气缸 + 推头 + 支架 叠装 ----------------
@pytest.mark.parametrize("cylinder,screw", [("CYL-ISO32x50", "M8"), ("CYL-ISO50x100", "M8")])
def test_cylinder_pusher_support_stack(tmp_path, cylinder, screw):
    bore = int(cylinder[7:9])
    d, _, _, am, _, nut_m = ROD_END[bore]
    pusher = modules.expand("rod-pusher", {**PUSHER, "cylinder": cylinder, "top_screw": screw}, prefix="RH")
    pitch = pusher["selected"]["rod"]["top_pitch"]
    support = modules.expand("four-post-support", {**POSTS, "mount_screw": screw, "mount_pitch_mm": pitch},
                             prefix="FP")
    thickness = support["selected"]["plate"]["T"]
    head_height = pusher["selected"]["rod"]["height"]
    recess = 9.0  # M8 沉孔深
    bolt = modules.screw_from_library(Library.default(), size=screw, grip_mm=thickness - recess,
                                      min_engagement_d=1, max_engagement_mm=2 * int(screw[1:]))
    assert int(screw[1:]) <= bolt["engagement"] <= pusher["parts"][0]["features"][1]["thread_depth"]

    service = CadService.from_config(None, None, str(tmp_path))
    service.change_begin("Stack")
    for spec in [*pusher["parts"], *support["parts"]]:
        service.build(PartSpec.model_validate(spec))
    components = [
        dict(id="cyl", source=f"lib:{cylinder}"),
        # 缸的活塞杆朝自身 -Z，推头和支架翻转 180° 使其 +Z 沿杆伸出方向
        dict(id="head", source="part:RH_RodHead", place=dict(align="CS_Rod", to="cyl.CS_RodEnd", rotate=[180, 0, 0])),
        dict(id="bottom", source="part:FP_Bottom", place=dict(to="head.CS_Origin", offset=[0, 0, head_height])),
    ]
    half = pitch / 2
    components += [dict(id=f"bolt{i}", source=f"lib:{bolt['code']}", place=dict(
        align="CS_Head", to="bottom.CS_Origin", offset=[x, y, thickness - recess]))
        for i, (x, y) in enumerate((x, y) for x in (-half, half) for y in (-half, half))]
    service.build(AssemblySpec.model_validate(dict(name="Stack", part_no="S-0", title="叠装", components=components)))
    boxes = {i.id: i.world_bbox for i in service._get("Stack").resolved.instances}
    shoulder = boxes["cyl"].zmin + am  # 缸在原位时杆朝 -Z：杆尖为 zmin，杆肩在其上 AM
    assert boxes["head"].zmax == pytest.approx(shoulder - nut_m)
    assert boxes["head"].zmin == pytest.approx(shoulder - nut_m - head_height)
    assert boxes["bottom"].zmax == pytest.approx(boxes["head"].zmin)  # 支架坐在推头上面
    hits = {frozenset((h["a"], h["b"])): h for h in service.interference("Stack")["interferences"]}
    # 允许的重叠只有：杆端螺纹在推头内（库缸只有外形框）、螺钉在沉孔和螺纹孔内
    allowed = {frozenset(("cyl", "head"))} | {frozenset((f"bolt{i}", other)) for i in range(4)
                                               for other in ("head", "bottom")}
    assert set(hits) <= allowed
    assert hits[frozenset(("cyl", "head"))]["overlap_mm"][2] == pytest.approx(am - nut_m)
    assert all(hits[frozenset((f"bolt{i}", "head"))]["overlap_mm"][2] == pytest.approx(bolt["engagement"])
               for i in range(4))

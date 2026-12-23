"""运动类机构模板：转台分度、伺服丝杠直线轴、摆动臂；以及回转运动在位姿和整机检查里的表达。数值手算复核。"""
import math

import pytest

from cadmcp.design.machine_check import check_machine
from cadmcp.errors import SPEC_INVALID, CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.assembly_resolve import apply, identity, motion_matrix
from cadmcp.registry import modules
from cadmcp.selftest import MODULE_INPUTS

TABLE, ARM, AXIS, XZ = (MODULE_INPUTS[n] for n in ("rotary-table", "rotary-gripper-arm", "servo-screw-axis", "xz-transfer"))
CASES = {"xz-transfer": XZ, "rotary-table": TABLE, "rotary-gripper-arm": ARM, "servo-screw-axis": AXIS}


def build(workspace, result):
    service = CadService.from_config(None, None, str(workspace))
    service.change_begin("Motion")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        overlaps = [f for f in item["rules"]["findings"] if f["rule"] in ("D009", "D022", "D023")]
        assert not overlaps, overlaps
    assert all(d["title_block"]["designer"] == "AI" for d in result["drawings"])
    hits = service.interference(result["assembly"]["name"])["interferences"]
    return {frozenset((h["a"], h["b"])) for h in hits}


def checks(result):
    return {c["name"]: c["actual"] for c in result["checks"]}


@pytest.mark.parametrize("name", ["rotary-table", "rotary-gripper-arm"])
def test_rotary_modules_build(tmp_path, name):
    result = modules.expand(name, CASES[name], prefix="MT")
    assert not build(tmp_path, result)


def test_servo_screw_axis_builds_with_only_expected_envelope_overlaps(tmp_path):
    result = modules.expand("servo-screw-axis", AXIS, prefix="MT")
    # mock 只比包围盒：轴穿过孔、座的位置会报重叠
    expected = [("base", "motor"), ("fixed", "screw"), ("support", "screw"), ("bracket", "motor"),
                ("motor", "coupling"), ("screw", "seat")]
    assert build(tmp_path, result) == {frozenset(p) for p in expected}


def test_rotary_table_hand_calculation():
    result = modules.expand("rotary-table", TABLE, prefix="MT")
    disc = math.pi / 4 * 0.32 ** 2 * 0.015 * 2700
    inertia = disc * 0.16 ** 2 / 2 + 4 * (1.0 * 0.12 ** 2 + 0.001)
    torque = inertia * 4 * (math.pi / 2) / 1.0 ** 2 + 0.5
    got = checks(result)
    assert got["负载转动惯量不超过样本允许值"] == pytest.approx(inertia, abs=1e-5)
    assert got["分度扭矩（含安全系数）不超过允许扭矩"] == pytest.approx(1.5 * torque, abs=1e-2)
    assert got["偏心载荷倾覆力矩"] == pytest.approx((9.81 + 50) * 0.12, abs=1e-3)
    span = 120 - 45
    assert got["工位处转盘挠度"] == pytest.approx((9.81 + 50) * span ** 3 / (3 * 69000 * 60 * 15 ** 3 / 12), abs=1e-4)
    holes = [f for f in result["parts"][1]["features"] if f["name"].startswith("Station")]
    assert len(holes) == 4 and result["motions"]["index"]["angle_deg"] == 90


def test_swing_arm_hand_calculation():
    result = modules.expand("rotary-gripper-arm", ARM, prefix="MT")
    s = result["selected"]["ra"]
    length, center = s["arm_l"] / 1000, s["arm_center"] / 1000
    mass = s["arm_l"] * s["arm_w"] * s["arm_t"] * 1e-9 * 2700
    inertia = mass * (length ** 2 + (s["arm_w"] / 1000) ** 2) / 12 + mass * center ** 2 + 0.5 * 0.15 ** 2
    got = checks(result)
    assert got["所需扭矩（按负载率）不超过输出扭矩"] == pytest.approx(inertia * 4 * math.pi / 0.5, abs=1e-3)
    assert got["末端动能不超过允许值"] == pytest.approx(inertia * (2 * math.pi) ** 2 / 2, abs=1e-4)
    assert got["倾覆力矩"] == pytest.approx(9.81 * (0.5 * 0.15 + mass * center), abs=1e-3)
    flipped = checks(modules.expand("rotary-gripper-arm", {**ARM, "axis_orientation": "horizontal"}, prefix="MT"))
    assert flipped["所需扭矩（按负载率）不超过输出扭矩"] > got["所需扭矩（按负载率）不超过输出扭矩"]


def test_servo_screw_axis_hand_calculation():
    result = modules.expand("servo-screw-axis", AXIS, prefix="MT")
    s = result["selected"]["ax"]
    got = checks(result)
    assert got["电机转速"] == pytest.approx(300 / 10 * 60)
    moving = s["moving_kg"]
    accel = 0.3 / 0.2
    assert got["丝杠压杆稳定（安全系数 2）"] == pytest.approx(0.01 * (moving * 9.81 + 50) + 20 + moving * accel, abs=1e-2)
    lever = (60 + 15 + 50 - 25) / 1000
    load = 10 * 9.81 + 50
    pitch = load * 0.02 + (10 * accel + 20) * lever
    block = (moving * 9.81 + 50) / 4 + pitch / (2 * 0.1) + load * 0.015 / (2 * 0.13)
    assert got["导轨静安全系数"] == pytest.approx(23000 / block, rel=1e-3)
    span = s["span"]
    buckling = 2.046 * math.pi ** 2 * 206000 * math.pi * 13 ** 4 / 64 / span ** 2 / 2
    assert result["checks"][5]["limit"] == pytest.approx(buckling, rel=1e-3)
    assert result["motions"]["slide"]["travel_mm"] == 300


@pytest.mark.parametrize("name,change,words", [
    ("rotary-table", {"rated_torque_Nm": 1}, "允许扭矩"),
    ("rotary-table", {"cycle_time_s": 3}, "节拍"),
    ("rotary-table", {"station_width_mm": 175}, "放不下宽"),
    ("rotary-table", {"impact_on_disc": True}, "超出适用范围"),
    ("rotary-gripper-arm", {"output_torque_Nm": 0.2}, "输出扭矩"),
    ("rotary-gripper-arm", {"arm_length_mm": 45}, "臂长"),
    ("rotary-gripper-arm", {"swing_angle_deg": 200}, "可调上限"),
    ("servo-screw-axis", {"motor_rated_Nm": 0.05}, "额定转矩"),
    ("servo-screw-axis", {"brg_height_mm": 55}, "轴承座高"),
    ("servo-screw-axis", {"rail_spacing_mm": 90}, "净宽"),
    ("xz-transfer", {"x_allow_moment_Nm": 5}, "力矩"),
    ("xz-transfer", {"x_allow_moment_Nm": 7.4}, "附加力矩"),
    ("xz-transfer", {"z_retract_force_N": 30}, "提升力"),
    ("xz-transfer", {"cycle_time_s": 3}, "节拍"),
    ("xz-transfer", {"x_guide_rod_mm": 8}, "下垂"),
    ("xz-transfer", {"x_moves_only_when_z_up": False}, "超出适用范围"),
    ("xz-transfer", {"tool_pitch_x_mm": 22, "tool_pitch_y_mm": 60}, "重叠"),
])
def test_stops_with_reason(name, change, words):
    with pytest.raises(CadError) as error:
        modules.expand(name, {**CASES[name], **change}, prefix="X")
    assert words in error.value.message and error.value.details["reasons"], error.value.message


@pytest.mark.parametrize("name,missing", [("rotary-table", "rated_torque_Nm"), ("rotary-gripper-arm", "body_h_mm"),
                                          ("servo-screw-axis", "screw_root_d_mm"),
                                          ("xz-transfer", "x_guide_play_mm")])
def test_missing_input_is_reported(name, missing):
    inputs = {k: v for k, v in CASES[name].items() if k != missing}
    with pytest.raises(CadError) as error:
        modules.expand(name, inputs, prefix="X")
    assert error.value.code == SPEC_INVALID and f"缺少输入 {missing}" in error.value.message


@pytest.mark.parametrize("query,module", [
    ("分度转台", "module/rotary-table"), ("index", "module/rotary-table"),
    ("伺服丝杠直线轴", "module/servo-screw-axis"), ("position", "module/servo-screw-axis"),
    ("摆动气缸翻转", "module/rotary-gripper-arm"), ("transfer", "module/rotary-gripper-arm"),
    ("两轴气缸取放搬运", "module/xz-transfer"),
])
def test_cad_find_reaches_the_modules(query, module):
    from cadmcp.gateway import server

    found = server.cad_find(query=query, kind="module")
    assert module in str(found), found


# ---------------- 回转运动 ----------------
def test_rotary_motion_moves_ports_about_the_axis():
    result = modules.expand("rotary-gripper-arm", ARM, prefix="MT")
    motion = result["motions"]["swing"]
    assert motion["kind"] == "rotary" and motion["axis"] == [0, 0, 1] and motion["angle_deg"] == 180
    start = [row[3] for row in result["frames"]["tool_face"]["matrix"]][:3]
    end = apply(motion_matrix(motion, 1.0), tuple(start))
    assert end == pytest.approx((-start[0], -start[1], start[2]), abs=1e-6)
    carried = {leaf["path"] for leaf in result["leaves"] if leaf["moves_with"] == "swing"}
    assert "arm" in carried and "actuator" not in carried


def test_machine_check_places_rotary_leaves_and_leaves_the_sweep_pending():
    motion = dict(kind="rotary", axis=[0, 0, 1], center=[0, 0, 0], angle_deg=90, states={"a": 0, "b": 1}, default="a")
    leaf = dict(path="arm", bbox=[90, 110, -5, 5, 0, 10], matrix=identity(), solid_is_box=True, moves_with="turn")
    block = dict(path="post", bbox=[-5, 5, 90, 110, 0, 10], matrix=identity(), solid_is_box=True, moves_with=None)
    instances = dict(A=dict(leaves=[leaf], motions={"turn": motion}, action_points={}),
                     B=dict(leaves=[block], motions={}, action_points={}))
    layout = dict(states=[dict(id="s0", set={"A": "a"}), dict(id="s1", set={"A": "b"})])
    poses = {s: dict(A=identity(), B=identity()) for s in ("s0", "s1")}
    findings, _ = check_machine(layout, poses, instances, {})
    codes = {(f["code"], f["level"]) for f in findings}
    assert ("sweep_not_checked", "pending") in codes  # 回转扫掠不下结论
    assert any(f["code"] == "solid_interference" and "s1" in f["message"] for f in findings), findings


def test_concurrent_envelope_follows_the_arc():
    from cadmcp.design.machine import _arc_boxes

    motion = dict(kind="rotary", axis=[0, 0, 1], center=[0, 0, 0], angle_deg=360)
    leaf = dict(bbox=[90, 110, -5, 5, 0, 10], matrix=identity())
    boxes = _arc_boxes(motion, identity(), leaf)
    reach = math.hypot(110, 5)
    assert max(b[3] for b in boxes) >= reach - 0.3 and min(b[0] for b in boxes) <= -reach + 0.3


def test_rotary_motion_declaration_is_validated():
    from cadmcp.registry.modules import MotionSpec

    base = dict(name="r", kind="rotary", states={"a": 0}, default="a", **{"from": "x.CS_A"})
    MotionSpec.model_validate({**base, "angle_deg": 90})
    for bad in ({}, {"angle_deg": 90, "to": "x.CS_B"}):
        with pytest.raises(ValueError):
            MotionSpec.model_validate({**base, **bad})
    with pytest.raises(ValueError):
        MotionSpec.model_validate(dict(name="l", states={"a": 0}, default="a", **{"from": "x.CS_A"}))


# ---------------- 串联运动（X-Z）----------------
def test_xz_transfer_builds_and_keeps_limit_deviation_rules(tmp_path):
    result = modules.expand("xz-transfer", XZ, prefix="MT")
    hits = build(tmp_path, result)
    assert not hits
    assert result["motions"]["z"]["rides_on"] == "x" and "rides_on" not in result["motions"]["x"]
    moves = {leaf["path"]: leaf["moves_with"] for leaf in result["leaves"]}
    assert (moves["xbody"], moves["xplate"], moves["bracket"], moves["zbody"], moves["zplate"], moves["toolplate"]) == \
        (None, "x", "x", "x", "z", "z")


def test_xz_transfer_hand_calculation():
    result = modules.expand("xz-transfer", XZ, prefix="MT")
    s = result["selected"]["xz"]
    bracket = s["bracket_h"] * s["bracket_w"] * s["bracket_t"] * 1e-9 * 2700
    tool = s["tool_l"] * s["tool_w"] * s["tool_t"] * 1e-9 * 2700
    m_z, m_x = 0.35 + tool + 0.8, 1.5 + bracket + 0.9 + tool + 0.8
    got = checks(result)
    assert got["X 轴所需推力（按负载率）不超过气缸推力"] == pytest.approx(m_x * (0.2 * 9.81 + 4 * 0.15 / 0.8 ** 2) / 0.5, abs=1e-2)
    assert got["Z 轴提升力（按负载率）不超过缩回拉力"] == pytest.approx(m_z * (9.81 * 1.2 + 4 * 0.05 / 0.4 ** 2) / 0.5, abs=1e-2)
    assert got["X 轴到位动能"] == pytest.approx(m_x * (2 * 0.15 / 0.8) ** 2 / 2, abs=1e-4)
    assert got["X 轴峰值速度"] == pytest.approx(375) and got["循环时间不超过节拍"] == pytest.approx(1.6 + 1.6 + 0.6)
    # 力矩：矩心在 X 缸体前端面，端板背面伸出 间隙+行程 = 160 mm
    zx = 16 + s["bracket_t"] + 18
    loads = [(1.5, 8), (bracket, 16 + s["bracket_t"] / 2), (0.9, zx), (tool + 0.8, zx)]
    weight = 9.81 * sum(m for m, _ in loads)
    a = sum(m * x for m, x in loads) / sum(m for m, _ in loads)
    static = weight * (160 + a) / 1000
    assert s["moment"] == pytest.approx(static, abs=1e-3)
    # 附加力矩：X 启停时悬挂质量 × 加速度 × 到导向中心的竖直距离；Z 启停时运动质量 × 加速度 × 水平距离
    front = s["uz"] + 55 + 8
    hang = (0.55 * s["uz"] + 0.35 * (front + 6) + tool * (front + 12 + s["tool_t"] / 2)
            + 0.8 * (front + 12 + s["tool_t"] + 60) + bracket * abs(s["bracket_uc"]))
    by_x, by_z = 4 * 0.15 / 0.8 ** 2 * hang / 1000, m_z * 4 * 0.05 / 0.4 ** 2 * (160 + zx) / 1000
    assert (s["moment_x"], s["moment_z"]) == pytest.approx((by_x, by_z), abs=1e-3)
    assert got["X 全伸出力矩（静力矩加加减速附加力矩）"] == pytest.approx(static + max(by_x, by_z), abs=1e-3)
    ei = 206000 * 2 * math.pi * 20 ** 4 / 64
    rods = weight * (160 ** 3 / 3 + 160 ** 2 * a / 2) / ei + weight * (160 ** 2 / 2 + 160 * a) / ei * zx
    droop = got["X 全伸出末端下垂（导向间隙+导杆与连接板变形）"]
    assert droop == pytest.approx(0.05 + rods + s["droop_bracket"], abs=1e-3)


def test_xz_pose_composes_both_axes():
    from cadmcp.ir.assembly_resolve import chain_matrix

    result = modules.expand("xz-transfer", XZ, prefix="MT")
    rows = result["motions"]
    tool = tuple(result["frames"]["tool_face"]["matrix"][i][3] for i in range(3))
    at = {"x": 1.0, "z": 1.0}
    moved = apply(chain_matrix(rows, "z", at.__getitem__), tool)
    assert moved == pytest.approx((tool[0] + 150, tool[1], tool[2] - 50))
    assert apply(chain_matrix(rows, "x", at.__getitem__), tool) == pytest.approx((tool[0] + 150, tool[1], tool[2]))


def test_chain_matrix_nests_a_child_inside_a_rotating_parent():
    from cadmcp.ir.assembly_resolve import chain_matrix

    rows = {"turn": dict(kind="rotary", axis=[0, 0, 1], center=[0, 0, 0], angle_deg=90),
            "reach": dict(axis=[1, 0, 0], travel_mm=10, rides_on="turn")}
    # 先在转臂上伸出，再随转臂转 90°
    assert apply(chain_matrix(rows, "reach", lambda _: 1.0), (100, 0, 0)) == pytest.approx((0, 110, 0), abs=1e-9)


@pytest.mark.parametrize("rows", [
    {"a": dict(rides_on="b"), "b": dict(rides_on="a")}, {"a": dict(rides_on="nothing")}])
def test_bad_chains_are_rejected(rows):
    from cadmcp.ir.assembly_resolve import motion_chain

    with pytest.raises(ValueError):
        motion_chain(rows, "a")


def test_rides_on_must_match_the_carrying_motion():
    from cadmcp.library import Library

    result = modules.expand("xz-transfer", XZ, prefix="MT")
    motions = [{k: v for k, v in dict(name=n, default="pick_up", states={"pick_up": 0},
                                      **{"from": f"{c}body.CS_{n.upper()}0", "to": f"{c}body.CS_{n.upper()}1"}).items()}
               for n, c in (("x", "x"), ("z", "z"))]
    for bad, words in (({}, "须写 rides_on: x"), ({"rides_on": "z"}, "循环")):
        rows = [motions[0], {**motions[1], **bad}]
        with pytest.raises(CadError) as error:
            modules.assembly_geometry(Library.default(), result["parts"], result["assembly"], motions=rows)
        assert words in error.value.message, error.value.message


def _xz_with_gripper():
    from test_parallel_gripper import INPUTS as GRIPPER  # 同一组虚构气爪样本

    gripper = modules.expand("parallel-gripper", GRIPPER, prefix="GR")
    fx, fy = gripper["selected"]["grip"]["fix_x"], gripper["selected"]["grip"]["plate_w"] / 2 - 10
    xz = modules.expand("xz-transfer", {**XZ, "tool_pitch_x_mm": 2 * fx, "tool_pitch_y_mm": 2 * fy}, prefix="XZ")
    return {"Move": xz, "Grip": gripper}


def test_gripper_mounts_on_the_z_axis_and_follows_both_motions():
    from test_design_posegraph import concept, layout, mate

    from cadmcp.design.machine import evaluate
    from cadmcp.library import Library

    pair = ("Move.tool_face", "Grip.base_face")
    # 一个取放循环按真实顺序列状态：Z 下 → 夹紧 → Z 升 → X 伸出 → Z 下 → 松开 → Z 升
    cycle = (("pick_up", "open"), ("pick_down", "open"), ("pick_down", "closed"), ("pick_up", "closed"),
             ("place_up", "closed"), ("place_down", "closed"), ("place_down", "open"), ("place_up", "open"))
    states = [dict(id=f"s{i}", set={"Move": move, "Grip": grip}) for i, (move, grip) in enumerate(cycle)]
    plan = layout(mates=[mate(*pair)], ground="Move.base_face", states=states)
    got = evaluate(plan, concept(["Move", "Grip"], [pair]), None, dict(files=[]), _xz_with_gripper(), {}, Library.default())
    codes = {f["code"] for f in got["findings"]}
    assert not codes & {"hole_mismatch", "hole_unmatched", "hole_type_mismatch", "pose_bad_motion",
                        "motion_state_uncovered", "stroke_unsolved", "state_invalid"}, got["findings"]
    at = [got["poses"][f"s{i}"]["Grip"]["offset"] for i in range(8)]
    home = at[0]
    for i, dx, dz in ((1, 0, -50), (3, 0, 0), (4, 150, 0), (5, 150, -50), (7, 150, 0)):
        assert at[i] == pytest.approx([home[0] + dx, home[1], home[2] + dz]), i


def test_stroke_sweep_of_one_axis_holds_the_other():
    """柱子挡在 X 行程中段、只够得着 Z 放下时的高度：Z 升起平移通过，单独走 X（Z 放下）须报出。"""
    motions = {"x": dict(axis=[1, 0, 0], travel_mm=100, states={"a": 0, "b": 1}, default="a"),
               "z": dict(axis=[0, 0, -1], travel_mm=50, states={"a": 0, "b": 1}, default="a", rides_on="x")}
    tool = dict(path="tool", bbox=[-5, 5, -5, 5, 60, 70], matrix=identity(), solid_is_box=True, moves_with="z")
    post = dict(path="post", bbox=[45, 55, -5, 5, 0, 30], matrix=identity(), solid_is_box=True, moves_with=None)
    instances = dict(A=dict(leaves=[tool], motions=motions, action_points={}),
                     B=dict(leaves=[post], motions={}, action_points={}))
    poses = {s: dict(A=identity(), B=identity()) for s in ("s0", "s1")}
    up = dict(states=[dict(id="s0", set={"A": "a"}), dict(id="s1", set={"A": "b"})])
    for z, expected in ((0, False), (1, True)):
        rows = {n: dict(m, states=dict(m["states"])) for n, m in motions.items()}
        rows["x"]["states"] = {"a": 0, "b": 1}
        rows["z"]["states"] = {"a": z, "b": z}
        findings, _ = check_machine(up, poses, dict(instances, A=dict(instances["A"], motions=rows)), {})
        assert any(f["code"].startswith("sweep") for f in findings) is expected, (z, findings)

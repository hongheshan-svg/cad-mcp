"""通用方法：每个给一条手算对照和一条缺输入/不合法的拒绝。算例全部虚构。"""
import copy
import math

import pytest

import retired_entries as retired
from cadmcp.errors import CadError
from cadmcp.gateway import generic
from cadmcp.registry import general
from cadmcp.registry.methods import METHODS as BASE

EXAMPLES = {m.entry.id.removeprefix("method/"): m.example for m in general.METHODS}
IDS = sorted(EXAMPLES)


def run(name, **changes):
    request = dict(copy.deepcopy(EXAMPLES.get(name) or next(m.example for m in BASE if m.entry.id == f"method/{name}")),
                   **changes)
    return generic.cad_run(f"method/{name}", request)["result"]


def reject(name, **changes):
    with pytest.raises(CadError):
        run(name, **changes)


def near(value):
    return pytest.approx(value, rel=1e-6, abs=1e-6)


@pytest.mark.parametrize("name", IDS)
def test_example_runs_states_limits_and_rejects_missing_input(name):
    result = run(name)
    assert result["assumptions"] and result["not_covered"]
    required = next(m for m in general.METHODS if m.entry.id == f"method/{name}").schema().get("required", [])
    assert required
    for key in required:
        broken = copy.deepcopy(EXAMPLES[name])
        broken.pop(key)
        with pytest.raises(CadError):
            generic.cad_run(f"method/{name}", broken)


@pytest.mark.parametrize("query,name", [
    ("料仓要装多少件才够节拍", "takt-buffer"), ("V形块钳口夹持力", "jaw-contact"), ("直线行程干涉", "linear-sweep"),
    ("回转干涉检查", "rotary-sweep"), ("盖板维护抽出路径", "service-path"), ("内六角扳手通道", "tool-access"),
    ("扳手摆角够不够", "wrench-swing"), ("盲孔螺钉长度", "screw-length"), ("螺栓组偏载受力", "bolt-group"),
    ("长槽调节行程", "slot-adjust"), ("安装孔位匹配姿态", "hole-pattern-pose"), ("转台回转力矩", "rotary-drive"),
    ("气缸推力滑台", "slide-drive"), ("缓冲器吸能", "damper-duty"), ("三点支承反力", "support-reactions"),
    ("钻孔深径比", "drill-limits"), ("管接头间距", "fitting-spacing"), ("装配顺序", "assembly-order"),
    ("方案比较选型", "option-compare"), ("移载导轨行程限位", "transfer-stroke"), ("多品种支承换型", "variant-supports"),
    ("气爪断气保持", "gripper-grip"),
])
def test_common_chinese_wording_finds_method(query, name):
    found = generic.cad_find(query, kind="method")
    rows = found.get("results") or found.get("entries") or found.get("items")
    assert f"method/{name}" in [r["id"] for r in rows][:5]


def test_takt_buffer():
    r = run("takt-buffer", capacity_pieces=1000)
    cycles = 3600 // 6 + 1                       # 601
    loaded = math.ceil(cycles * 2 / 0.9) + 20    # 1356
    assert (r["cycles"], r["loaded_pieces"]) == (cycles, loaded)
    assert r["bulk_volume_L"] == near(loaded * 800 / 0.5 / 1e6)
    assert r["capacity_autonomy_s"] == near(math.floor(980 * 0.9) // 2 * 6) and not r["capacity_sufficient"]
    reject("takt-buffer", fill_fraction=None)


def test_jaw_contact():
    r = run("jaw-contact")
    s = math.sin(math.radians(45))
    capacity = 0.15 * 4 / (2 * s) * 80                  # 4 处法向力 F/(2 sin45)
    need = 2 * 0.5 * (9.81 + 5)
    twist = 2 * 50 / (capacity * 19.9 / 2)
    assert r["axial_capacity_N"] == near(capacity)
    assert r["combined_utilization"] == near(need / capacity + twist)
    assert r["contact_half_spread_mm"][1] == near(20.1 / 2 * math.cos(math.radians(45)))
    assert r["contact_height_above_apex_mm"][0] == near(9.95 * (1 / s - s))
    compliance = (1 - 0.3 ** 2) / 206000 + (1 - 0.33 ** 2) / 69000
    assert r["contact_pressure_MPa"] == near(math.sqrt(120 / (2 * s) / 20 / (math.pi * 9.95 * compliance)))
    weak = run("jaw-contact", retention=dict(basis="合成", residual_jaw_force_N=0, stop_accel_m_s2=5,
                                            required_hold_s=10, guaranteed_hold_s=60))
    assert not weak["retention"]["holds"]
    assert not run("jaw-contact", v_face_half_width_mm=7.5)["contacts_on_face"]
    # 开口：V 面单爪行程差 (20.1−19.9)/(2 sin45)，加取放间隙 1
    assert r["jaw_travel_range_mm"]["v"] == near(0.2 / (2 * s))
    assert r["required_stroke_per_jaw_mm"] == near(0.2 / (2 * s) + 1) and r["stroke_ok"]
    short = run("jaw-contact", gripper_stroke_per_jaw_mm=1)
    assert not short["holds"] and not short["stroke_ok"] and short["reasons"]
    # 爪口深 = 半宽/tan45 = 14，可用 = 9.95/sin45 − 1 = 13.07：两爪先相碰
    deep = run("jaw-contact", v_face_half_width_mm=14)
    assert deep["v_mouth_room_mm"] == near(9.95 / s - 1) and not deep["jaws_clear"] and not deep["holds"]
    one_v = run("jaw-contact", jaws="v_flat", v_face_half_width_mm=14)
    assert one_v["v_mouth_room_mm"] == near(9.95 / s + 9.95 - 1) and one_v["jaws_clear"]
    assert one_v["jaw_travel_range_mm"]["flat"] == near(0.1)
    flat = run("jaw-contact", shape="flat", jaws="flat_flat", torque_Nmm=0, width_min_mm=29.8, width_max_mm=30.2,
               contact_width_mm=10)
    assert flat["jaw_travel_range_mm"]["flat"] == near(0.2)
    reject("jaw-contact", shape="flat", jaws="flat_flat", torque_Nmm=0)
    reject("jaw-contact", friction_basis="")
    reject("jaw-contact", jaw_force_max_N=10)


def test_linear_and_rotary_sweep():
    assert run("linear-sweep")["nearest_separated"]["min_gap_mm"] == near(80 - 10 - 50)
    hit = run("rotary-sweep", stationary={"Stop": [-4, 4, 50, 60, 0, 5]})
    assert not hit["passed"] and hit["pairs"][0]["overlap"]
    reject("linear-sweep", moving=[])
    reject("rotary-sweep", clearance_mm=-1)


def test_service_path():
    r = run("service-path")
    assert r["candidates"][0]["steps"][0]["at_mm"] == [0, 0, 30]
    assert not r["candidates"][0]["steps"][0]["unresolved"]
    reject("service-path", paths=[dict(name="diag", steps_mm=[[1, 0, 1]], cost=1)])


def test_tool_access():
    row = run("tool-access")["candidates"][0]
    assert row["engagement_mm"] == near(3.5 - 0.1)        # 插入量减深度误差
    reject("tool-access", drivers=[])


def test_wrench_swing():
    r = run("wrench-swing", clearance_mm=0)
    assert r["max_free_deg"] == near(360 - 2 * math.degrees(math.asin((5 + 5) / 50)))
    boxed = [dict(name=f"b{a}", center_mm=[30 * math.cos(math.radians(a)), 30 * math.sin(math.radians(a))],
                  radius_mm=8) for a in range(0, 360, 45)]
    assert run("wrench-swing", obstacles=boxed)["status"] == "blocked"
    reject("wrench-swing", step_deg=0)


def test_screw_length():
    r = run("screw-length")
    first = r["candidates"][0]                             # M×16：15.7 − 10.1 = 5.6 < 6
    assert first["projection_min_mm"] == near(5.6) and first["failures"]
    assert r["selected_length_mm"] == 20 and r["candidates"][1]["thread_margin_min_mm"] == near(12 - 10.4)
    reject("screw-length", candidates=[])


def test_bolt_group():
    parts = [dict(name="arm", center_mm=[100, 0, 100], mass_kg=3, inertia_bound_kg_m2=0)]
    r = run("bolt-group", parts=parts)
    fx, fz = 1.5 * 3 * -5, 1.5 * 3 * -9.81                 # 惯性力与重力，乘设计系数
    moment = 100 * fx - 100 * fz                           # My = z·Fx − x·Fz
    tension = fz / 4 + moment * 40 / (4 * 40 ** 2)
    assert r["worst_per_bolt"]["opening_N"] == near(tension)
    assert r["worst_per_bolt"]["transverse_N"] == near(abs(fx) / 4)
    reject("bolt-group", parts=[])
    reject("bolt-group", points_mm=[[0, 0, 0], [1, 0, 0], [2, 0, 0]])


def test_slot_adjust():
    interval = run("slot-adjust")["directions"][0]["interval_mm"]
    # 节距半长 5 + 半径余量 (6.6−6)/2 扣位置误差和间隙，位于圆端内
    assert interval == pytest.approx([-interval[1], interval[1]])
    assert 5 < interval[1] <= 5 + (6.6 - 6) / 2 - 0.05
    reject("slot-adjust", slots=[])


def test_hole_pattern_pose():
    rows = run("hole-pattern-pose")["candidates"]
    assert sorted(c["angle_deg"] for c in rows) == near([-90, 90])
    assert rows[0]["minimum_margin_mm"] == near((6 - 5.9) / 2)
    reject("hole-pattern-pose", datums=["a", "a"])


def test_rotary_drive():
    r = run("rotary-drive")
    inertia = 0.02 + 0.001 + 0.001 + 1 * 0.12 ** 2
    accel = 2 * math.pi * math.radians(90) / 0.6 ** 2
    assert r["inertia_kg_m2"] == near(inertia)
    assert r["required_torque_Nm"] == near(1.5 * (inertia * accel + 0.5))
    tilted = run("rotary-drive", axis_tilt_deg=90, actuator_torque_min_Nm=1.0)
    assert tilted["gravity_torque_Nm"] == near(1 * 0.12 * 9.81) and not tilted["drive_sufficient"]
    reject("rotary-drive", safety_factor=0.8)


def test_slide_drive():
    r = run("slide-drive")
    accel = 4.5 * 0.2 / 0.8 ** 2
    assert r["required_extend_N"] == near(1.5 * (10 * accel + 0.02 * 98.1 + 5 + 20))
    assert r["push_min_N"] == near(math.pi * 32 ** 2 / 4 * 0.4 * 0.7)
    assert r["structure_force_N"] == near(math.pi * 32 ** 2 / 4 * 0.6)
    lift = run("slide-drive", incline_deg=90)
    # 竖直回程：a − g < 0，重力净帮助按 0 计，只剩阻力和工艺力
    assert lift["required_retract_N"] == near(1.5 * (5 + 20))
    steep = run("slide-drive", incline_deg=30, move_time_s=0.3, offset_load_normal_N=50)
    a, beta = 4.5 * 0.2 / 0.3 ** 2, math.radians(30)
    per_mass = a + 9.81 * (0.02 * math.cos(beta) - math.sin(beta))
    assert steep["required_retract_N"] == near(1.5 * (10 * per_mass + 0.02 * 50 + 5 + 20))
    assert lift["required_brake_N"] == near(1.5 * (10 * accel + 98.1))
    reject("slide-drive", friction_basis="")


def test_slide_drive_guide_moments():
    loads = dict(cg_mm=[0, 30, 50], drive_mm=[0, 0, 0],
                 forces=[dict(at_mm=[100, 0, 0], force_N=[0, 0, -40])])
    r = run("slide-drive", guide_loads=loads)["guide_moment_peak"]
    a = 4.5 * 0.2 / 0.8 ** 2
    fx, fz = -10 * a, -10 * 9.81                      # 体力：惯性（取任一向）与重力
    # Mx = y·Fz；My = z·Fx − x·Fz 加外力 −100·(−40)；Mz = −y·Fx
    assert r["Mx_Nmm"] == near(30 * -fz) and r["Mz_Nmm"] == near(30 * abs(fx))
    assert r["My_Nmm"] == near(50 * abs(fx) + 100 * 40)
    reject("slide-drive", guide_loads=dict(loads, cg_mm=[0, 0]))


def test_drill_tap_reserve():
    r = run("drill-limits", thread_depth_max_mm=17, tap_reserve_mm=4)
    assert r["tap_reserve_min_mm"] == near(3) and r["failures"] == ["tap_reserve"]
    reject("drill-limits", tap_reserve_mm=4)


def test_damper_duty():
    r = run("damper-duty")
    energy = 5 * 0.5 ** 2 / 2 + 100 * 10 / 1000
    assert r["demand"]["energy_J"] == near(energy)
    assert r["demand"]["effective_mass_kg"] == near(2 * energy / 0.25)
    assert r["demand"]["energy_J_h"] == near(energy * 600)
    reject("damper-duty", moving_mass_kg=None)
    reject("damper-duty", direction="down")


def test_support_reactions():
    bounds = run("support-reactions")["cases"][0]["reaction_bounds_n"]
    top = 30 / 80 * 120
    assert bounds["c"] == near([top, top]) and bounds["a"] == near([(120 - top) / 2] * 2)
    reject("support-reactions", contacts_xy_mm={"a": [0, 0], "b": [1, 0]})


def test_drill_limits():
    r = run("drill-limits")
    tip = 5.1 / 2 / math.tan(math.radians(59))
    assert r["depth_ratio"] == near(20.5 / 5) and r["side_wall_mm"] == near(6 - 2.55 - 0.1)
    assert r["bottom_wall_mm"] == near((25 - 0.2) - (20 + 0.5) - tip) and r["passed"]
    reject("drill-limits", depth_upper_mm=None)
    reject("drill-limits", material_lower_mm=None)
    through = run("drill-limits", through=True, depth_mm=None, depth_upper_mm=None, material_lower_mm=None)
    assert through["bottom_wall_mm"] is None
    assert run("drill-limits", material_mm=22)["failures"] == ["bottom_wall"]
    reject("drill-limits", through=True)


def test_fitting_spacing():
    check = run("fitting-spacing")["checks"][0]
    envelope = 14 * 2 / math.sqrt(3)
    assert check["required_mm"] == near((20 + envelope) / 2 + 1) and check["available_mm"] == near(29.8)
    reject("fitting-spacing", fittings=[])


def test_assembly_order():
    r = run("assembly-order")
    assert r["steps"][0]["parts"] == ["base", "top"]
    assert r["steps"][0]["approach"]["contact_review"]["matched"]
    reject("assembly-order", fastenings=[])


def test_option_compare():
    assert run("option-compare")["preferred"] == ["A"]
    options = copy.deepcopy(EXAMPLES["option-compare"]["options"])
    options[0]["total_cost"] = None
    assert run("option-compare", options=options)["status"] == "incomplete_comparison"
    options[0]["feasible"] = False
    reject("option-compare", options=options)


def test_transfer_stroke():
    r = run("transfer-stroke")
    assert r["guide_offsets_mm"] == near([0 - 20, 200 - 60])      # 导轨两端减滑块两端
    assert r["drive_offsets_mm"] == near([0, 100])
    reject("transfer-stroke", stroke_mm=0)


def test_variant_supports():
    row = run("variant-supports")["supports"]["left"]
    assert row["mode"] == "fixed" and row["x"]["range_mm"] == near([10 + 5.5, 30 - 5.5])
    variants = copy.deepcopy(EXAMPLES["variant-supports"]["variants"])
    variants[1]["zones_mm"]["left"] = [40, 70, 0, 30]
    moved = run("variant-supports", variants=variants)["supports"]["left"]
    assert moved["mode"] == "one_axis" and moved["x"]["travel_mm"] == near(45.5 - 24.5)
    reject("variant-supports", variants=variants[:1])


def test_gripper_grip_keeps_old_output_and_adds_retention():
    old = run("gripper-grip")
    assert "retention" not in old and "assumptions" not in old
    held = dict(basis="合成单向阀", residual_jaw_force_N=40, stop_accel_m_s2=5, required_hold_s=10,
                guaranteed_hold_s=60)
    new = run("gripper-grip", retention=held, jaw_force_max_N=60)
    assert new["combined_utilization"] == old["combined_utilization"]
    assert new["retention"]["combined_utilization"] == old["combined_utilization"] and \
        new["retention"]["holds"] == (old["combined_utilization"] <= 1)
    assert new["finger_stress_MPa"] == pytest.approx(6 * 60 * 35 / (24 * 4 ** 2), abs=0.05)
    assert not run("gripper-grip", retention=dict(held, residual_jaw_force_N=0))["retention"]["holds"]
    reject("gripper-grip", jaw_force_max_N=10)


def test_core_tool_count_is_unchanged():
    from cadmcp.gateway.tool_profile import CORE

    assert len(CORE) <= 40


@pytest.mark.parametrize("name,tool", [
    ("linear-sweep", "cad_plan_linear_clearance"), ("rotary-sweep", "cad_plan_rotary_clearance"),
    ("service-path", "cad_plan_service_route"), ("tool-access", "cad_plan_socket_access"),
    ("slot-adjust", "cad_plan_slot_pattern_motion"), ("hole-pattern-pose", "cad_search_mounting_poses"),
    ("damper-duty", "cad_screen_damper_duty"), ("support-reactions", "cad_check_support_envelope"),
    ("assembly-order", "cad_plan_assembly_order"), ("transfer-stroke", "cad_plan_guided_axis"),
])
def test_same_numbers_as_old_tool(name, tool):
    """旧工具下线前逐项对照：新方法只多出假设和未覆盖条件。"""
    from cadmcp.gateway import server

    model = next(m for m in general.METHODS if m.entry.id == f"method/{name}").input_model
    typed = model.model_validate(copy.deepcopy(EXAMPLES[name]))
    fn = getattr(server if hasattr(server, tool) else retired, tool)
    if name == "assembly-order":
        old = fn(typed.components, typed.joins, typed.fastenings)
    else:
        old = fn(model.__mro__[1].model_validate(typed.model_dump()) if name == "damper-duty" else typed)
    new = run(name)
    for key, value in old.items():
        if key != "ok":
            assert new[key] == value, key


def test_screw_length_matches_blind_screw_and_rotary_demand_matches_index_cycle():
    from cadmcp.blind_screw import blind_screw

    old = blind_screw(dict(length_mm=20, length_lower_mm=-0.3, length_upper_mm=0.3, grip_mm=10, grip_lower_mm=-0.1,
                           grip_upper_mm=0.1, thread_depth_mm=12, thread_depth_lower_mm=0, thread_depth_upper_mm=1,
                           pilot_depth_mm=15, pilot_depth_lower_mm=0, pilot_depth_upper_mm=1,
                           min_projection_mm=6, min_thread_margin_mm=0.5))
    new = run("screw-length")["candidates"][1]
    assert new["projection_min_mm"] == old["projection_min_mm"] and new["failures"] == old["failures"]
    r = run("rotary-drive")
    # 正弦加速度转位：峰值力矩 = 偏置 0.5 + J·2πθ/T²
    assert r["peak_torque_Nm"] == near(0.5 + r["inertia_kg_m2"] * math.tau * math.radians(90) / 0.6 ** 2)

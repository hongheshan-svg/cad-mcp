"""直线导向推送单元：载荷手算、数值法核对挠度、模板展开出图、超范围报错。"""
import math

import pytest

from cadmcp.errors import CadError
from cadmcp.fixture_calc import guided_unit_loads
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.registry import modules
from cadmcp.selftest import MODULE_INPUTS

INPUTS = MODULE_INPUTS["guided-push"]
LOADS = dict(orientation="horizontal", payload_kg=4, carried_kg=0, rod_kg=0, cg_ahead_mm=29, cg_offset_mm=0,
             pitch_mm=80, gap_mm=11, stroke_mm=50, plate_mm=20, rod_d_mm=12, bush_mm=24, bush_clearance_mm=0.035, friction=0.2,
             process_force_N=10, speed_mm_s=200, accel_time_s=0.1)


def test_horizontal_hand_calculation():
    # G=39.24 N，a=11+50+20+29=110；每杆 19.62 N：R前=19.62×134/24=109.545，ΣR=39.24×(1+220/24)=398.94
    r = guided_unit_loads(**LOADS)
    assert r["reaction_max_N"] == pytest.approx(109.5, abs=0.1)
    assert r["friction_N"] == pytest.approx(0.2 * 398.94, abs=0.1)
    assert r["extend_force_N"] == pytest.approx(79.8 + 10 + 4 * 2, abs=0.1)
    assert r["stress_MPa"] == pytest.approx(19.62 * 110 / (math.pi * 12 ** 3 / 32), abs=0.1)
    assert r["kinetic_J"] == pytest.approx(0.08)


def test_vertical_moment_hand_calculation():
    # M = 4×9.81×30 = 1177.2；每杆 588.6；R = 588.6/24 = 24.525
    r = guided_unit_loads(**{**LOADS, "orientation": "vertical_up", "cg_offset_mm": 30})
    assert r["reaction_max_N"] == pytest.approx(24.5, abs=0.1)
    assert r["extend_force_N"] == pytest.approx(0.2 * 4 * 24.525 + 10 + 8 + 39.24, abs=0.1)
    assert r["retract_force_N"] == 0


def test_end_drop_adds_bush_clearance_to_beam_deflection():
    # Φ16 H8/f7：c = 0.027 − (−0.034) = 0.061；套长 32，末端距导套前端 p = 11+139+20 = 170（重心在推板前面，a = p）
    # 间隙项 c·(1/2 + p/L) = 0.061×(0.5 + 170/32) = 0.3546；
    # 变形 F·a²(a+L)/(3EI)：F = 19.62，I = π·16⁴/64 = 3217 → 19.62×28900×202/(3×206000×3217) = 0.0576
    r = guided_unit_loads(**{**LOADS, "cg_ahead_mm": 0, "stroke_mm": 139, "rod_d_mm": 16, "bush_mm": 32,
                             "bush_clearance_mm": 0.061})
    assert r["clearance_sag_mm"] == pytest.approx(0.3546, abs=1e-4)
    assert r["deflection_elastic_mm"] == pytest.approx(0.0576, abs=1e-4)
    assert r["deflection_mm"] == pytest.approx(0.4122, abs=2e-4)


def test_end_drop_is_taken_at_plate_front_in_both_orientations():
    # 水平、只有推板质量：a = 11+50+10 = 71，末端 p = 81。δ(a) = 19.62×71²×95/(3EI) = 0.01494，
    # θ(a) = 19.62×71×(2×24+3×71)/(6EI) = 0.000289（EI = 206000×1017.9），合计 0.01494+0.000289×10 = 0.01783
    r = guided_unit_loads(**{**LOADS, "payload_kg": 0, "carried_kg": 4})
    assert r["deflection_elastic_mm"] == pytest.approx(0.0178, abs=1e-4)
    assert r["clearance_sag_mm"] == pytest.approx(0.035 * (0.5 + 81 / 24), abs=1e-4)
    # 竖直、偏心 30：每杆 M = 588.6；杆端 M·61×(48+183)/(6EI) = 0.00659，转角 M(24+183)/(3EI) = 0.000194 × 板厚 20
    r = guided_unit_loads(**{**LOADS, "orientation": "vertical_up", "cg_offset_mm": 30})
    assert r["deflection_elastic_mm"] == pytest.approx(0.0105, abs=1e-4)
    assert r["clearance_sag_mm"] == pytest.approx(0.1356, abs=1e-4)


def test_default_design_meets_drop_limit_with_clearance():
    # Φ12 H7/g6 间隙 0.035；导套从 24 加长到 36 才使 间隙 + 变形 ≤ 0.2
    unit = modules.expand("guided-push", INPUTS, prefix="JG")["selected"]["unit"]
    assert (unit["rod_d"], unit["bush_l"], unit["bush_clearance"]) == (12, 36, 0.035)
    assert unit["deflection_mm"] == pytest.approx(unit["clearance_sag_mm"] + unit["deflection_elastic_mm"], abs=2e-4)
    assert unit["deflection_mm"] <= 0.2


def test_deflection_matches_numeric_beam_integration():
    """独立数值法：按弯矩图对外伸梁两次积分（不用闭式解）。"""
    r = guided_unit_loads(**LOADS)
    force, a, span, ei = 19.62, 110.0, 24.0, 206000 * math.pi * 12 ** 4 / 64
    n = 20000
    step = (span + a) / n
    slope = y = 0.0
    at_support = 0.0
    for k in range(n):
        x = (k + 0.5) * step
        moment = force * a * x / span if x <= span else force * (span + a - x)
        slope += moment / ei * step
        y += slope * step
        if x <= span:
            at_support = y
    # 两端支承处位移为零：扣掉由支座 1 转角决定的刚体转动
    assert abs(y - at_support * (span + a) / span) == pytest.approx(r["deflection_elastic_mm"], rel=0.01)


@pytest.mark.parametrize("change,words", [({"cg_offset_mm": 50}, "超过导杆中心距的一半"),
                                          ({"orientation": "vertical_down"}, "只支持")])
def test_load_model_stops(change, words):
    with pytest.raises(CadError, match=words):
        guided_unit_loads(**{**LOADS, **change})


def test_method_runs_through_registry():
    out = server.cad_run("method/guided-unit", LOADS)
    assert out["ok"] and out["result"]["total_kg"] == 4


@pytest.mark.parametrize("change", [{}, {"orientation": "vertical_up", "payload_kg": 8, "stroke_mm": 100},
                                    {"payload_kg": 6, "cg_ahead_mm": 40, "stroke_mm": 160}])
def test_builds_and_draws(tmp_path, change):
    result = modules.expand("guided-push", {**INPUTS, **change}, prefix="JG")
    unit = result["selected"]["unit"]
    assert unit["cyl_stroke"] >= {**INPUTS, **change}["stroke_mm"]
    assert unit["extend_force_N"] <= unit["extend_available_N"]
    service = CadService.from_config(None, None, str(tmp_path))
    service.change_begin("Guide")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        assert not [f for f in item["rules"]["findings"] if f["rule"] in ("R002", "R010", "D009", "D022", "D023")]
    boxes = {i.id: i.world_bbox for i in service._get(result["assembly"]["name"]).resolved.instances}
    # 缩回时推板在导向座前方；导杆尾端在全伸出后仍穿过整个导套
    assert boxes["push"].zmin == pytest.approx(boxes["body"].zmax + unit["gap"])
    assert boxes["rod1"].zmax == pytest.approx(boxes["push"].zmin)
    assert boxes["rod1"].zmin + unit["cyl_stroke"] <= boxes["bush1"].zmin
    assert modules.read("module/guided-push")["entry"]["status"] == "draft"


def test_heavier_load_picks_bigger_rod():
    light = modules.expand("guided-push", INPUTS, prefix="JG")["selected"]["unit"]
    heavy = modules.expand("guided-push", {**INPUTS, "payload_kg": 15, "cg_ahead_mm": 40, "pressure_MPa": 0.6},
                           prefix="JG")["selected"]["unit"]
    assert heavy["rod_d"] > light["rod_d"]


@pytest.mark.parametrize("change,words", [
    ({"payload_kg": 30, "cg_ahead_mm": 200, "stroke_mm": 200}, "仍不够|行程|推力"),
    ({"stroke_mm": 500}, "stroke_mm"),
    ({"cushion_energy_J": 0.02, "payload_kg": 10, "speed_mm_s": 500}, "缓冲"),
    ({"torque_about_travel_axis": True}, "torque_about_travel_axis"),
])
def test_out_of_range_stops(change, words):
    with pytest.raises(CadError, match=words):
        modules.expand("guided-push", {**INPUTS, **change}, prefix="JG")

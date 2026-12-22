"""平行气爪模板：夹持手算、展开建模出图、手指随开口变化、超范围报错。"""
import math

import pytest

from cadmcp.errors import CadError
from cadmcp.fixture_calc import gripper_grip
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.registry import modules
from cadmcp.selftest import MODULE_INPUTS

INPUTS = MODULE_INPUTS["parallel-gripper"]
GRIP = dict(part_mass_kg=0.2, accel_m_s2=5, friction=0.2, safety_factor=4, cg_offset_mm=5, grip_length_mm=35,
            pad_height_mm=10, pad_width_mm=24, jaw_force_N=40, finger_thickness_mm=4, finger_width_mm=24)


def test_grip_hand_calculation():
    # 载荷 4×0.2×14.81 = 11.848 N；需要单指力 11.848/0.4 = 29.62 N
    r = gripper_grip(**GRIP)
    assert r["required_force_N"] == 29.62
    assert r["torque_Nm"] == pytest.approx(11.848 * 5 / 1000, abs=1e-4)
    assert r["torque_capacity_Nm"] == pytest.approx(4 / 3 * 0.2 * 40 * math.sqrt(240 / math.pi) / 1000, abs=1e-4)
    assert r["finger_stress_MPa"] == pytest.approx(6 * 40 * 35 / (24 * 16), abs=0.1)
    assert r["finger_deflection_mm"] == pytest.approx(40 * 35 ** 3 / (3 * 69000 * 24 * 4 ** 3 / 12), abs=1e-4)
    assert server.cad_run("method/gripper-grip", GRIP)["ok"]


def test_linear_and_torsional_friction_are_checked_together():
    # 直线 29.62/40 = 0.7405；扭转 0.05924/0.09323 = 0.6354；各自 ≤1，线性合成 1.376 > 1
    r = gripper_grip(**GRIP)
    assert r["linear_utilization"] == pytest.approx(0.7405, abs=1e-4)
    assert r["torsion_utilization"] == pytest.approx(0.6354, abs=1e-3)
    assert r["combined_utilization"] == pytest.approx(1.376, abs=1e-3)
    with pytest.raises(CadError, match="合成利用率"):
        modules.expand("parallel-gripper", {**INPUTS, "jaw_force_N": 40, "cg_offset_mm": 5}, prefix="JG")


@pytest.mark.parametrize("change", [{}, {"part_width_mm": 16, "jaw_w_mm": 8, "jaw_open_x_mm": 22},
                                    {"part_width_mm": 90, "grip_height_mm": 50, "jaw_screw": "M3",
                                     "jaw_hole_pitch_mm": 8}])
def test_builds_and_draws(tmp_path, change):
    inputs = {**INPUTS, **change}
    result = modules.expand("parallel-gripper", inputs, prefix="JG")
    grip = result["selected"]["grip"]
    # 张开时每侧离工件不少于给定间隙，闭合到底能压住工件
    assert grip["open_gap"] >= inputs["part_width_mm"] + 2 * inputs.get("open_clearance_mm", 1)
    assert grip["closed_gap"] < inputs["part_width_mm"]
    service = CadService.from_config(None, None, str(tmp_path))
    service.change_begin("Grip")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        assert not [f for f in item["rules"]["findings"] if f["rule"] in ("R002", "R010", "D009", "D022", "D023")]
    assert not service.interference(result["assembly"]["name"])["interferences"]
    boxes = {i.id: i.world_bbox for i in service._get(result["assembly"]["name"]).resolved.instances}
    assert boxes["finger1"].xmax == pytest.approx(-boxes["finger2"].xmin)  # 两指对称
    assert modules.read("module/parallel-gripper")["entry"]["status"] == "draft"


@pytest.mark.parametrize("change,words", [
    ({"jaw_force_N": 20}, "闭合力|夹持力"),
    ({"stroke_per_jaw_mm": 1.5}, "行程"),
    ({"max_part_force_N": 30}, "超过工件受夹面"),
    ({"grip_height_mm": 80}, "样本允许值|应力|变形|力矩"),
    ({"part_width_mm": 20}, "沉孔"),
    ({"must_hold_on_air_loss": True}, "must_hold_on_air_loss"),
])
def test_out_of_range_stops(change, words):
    with pytest.raises(CadError, match=words):
        modules.expand("parallel-gripper", {**INPUTS, **change}, prefix="JG")

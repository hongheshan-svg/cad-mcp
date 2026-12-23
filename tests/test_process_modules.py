"""工艺类机构模板：压装、拧紧、平带输送、气动夹紧。外购件参数全部是虚构值；关键校核用手算复核。"""
import math

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.registry import modules
from cadmcp.selftest import MODULE_INPUTS

# 带传动空心轴电机：传动轴穿过侧板轴承孔，AABB 复核报两处假干涉
ALLOWED_OVERLAPS = {"belt-conveyor": {frozenset({"side_left", "drive"}), frozenset({"side_right", "drive"})}}
NAMES = ["press-station", "screwdriving-station", "belt-conveyor", "power-clamp"]


def expand(name, **change):
    return modules.expand(name, {**MODULE_INPUTS[name], **change}, prefix="T")


def values(result):
    return next(iter(result["selected"].values()))


@pytest.mark.parametrize("name", NAMES)
def test_builds_with_drawings(tmp_path, name):
    result = expand(name)
    assert result["ports"] and result["motions"] is not None and result["action_points"]
    assert all(c["passed"] for c in result["checks"])
    service = CadService.from_config(None, None, str(tmp_path))
    service.change_begin("Process")
    out = [service.build(PartSpec.model_validate(p)) for p in result["parts"]]
    out.append(service.build(AssemblySpec.model_validate(result["assembly"])))
    out += [service.build(DrawingSpec.model_validate(d)) for d in result["drawings"]]
    for item in out:
        assert item["regen"]["status"] == "ok" and item["rules"]["passed"], item["rules"]
        overlaps = [f for f in item["rules"]["findings"] if f["rule"] in ("D009", "D022", "D023")]
        assert not overlaps, overlaps
    found = service.interference(result["assembly"]["name"])["interferences"]
    pairs = {frozenset(i.split("/")[0].rsplit(":", 1)[0] for i in (f["a"], f["b"])) for f in found}
    assert pairs <= ALLOWED_OVERLAPS.get(name, set()), found


def test_press_hand_calculation():
    v = values(expand("press-station"))
    # 单柱轴力 = F/4 + F·e/(2·柱距)
    assert v["post_force_N"] == pytest.approx(8000 / 4 + 8000 * 10 / (2 * 125))
    span = math.hypot(v["PX"], v["PY"])
    b, t = v["plate_w"], v["top_t"]
    assert v["top_stress_MPa"] == pytest.approx(1.5 * 8000 * span / (b * t ** 2), abs=0.01)
    assert v["top_deflection_mm"] == pytest.approx(8000 * span ** 3 / (4 * 206000 * b * t ** 3), abs=1e-5)
    assert v["post_stretch_mm"] == pytest.approx(
        2320 * v["post_h"] / (206000 * math.pi / 4 * v["post_d"] ** 2), abs=1e-5)


def test_screwdriving_hand_calculation():
    v = values(expand("screwdriving-station"))
    assert v["travel"] == 16 + 20  # 螺钉长 + 接近间隙
    assert v["down_force_N"] == pytest.approx(30 + (0.9 + 0.4 + 0.4) * 9.81, abs=0.1)
    assert v["clamp_hold_Nm"] == pytest.approx(0.12 * (1.5 * 1000 / (0.2 * 5)) * 40 / 1000)
    assert v["attach_bolt_N"] == pytest.approx(v["down_force_N"] * 66 / (2 * 60) + 2 * 1000 / (2 * 40), abs=0.1)


def test_conveyor_hand_calculation():
    v = values(expand("belt-conveyor"))
    moving = 3 * 1 + 2.4 * 150 * 600e-6  # 带上 3 件 + 上层带
    pull = 0.3 * 9.81 * moving + moving * 0.1 / 0.5
    assert v["pull_N"] == pytest.approx(pull, abs=0.02)
    k = math.exp(0.3 * math.pi)
    assert v["tight_N"] == pytest.approx(pull * k / (k - 1), abs=0.02)
    assert v["torque_Nm"] == pytest.approx(pull * 62 / 2000, abs=0.002)
    assert v["rpm_need"] == pytest.approx(0.1 * 60 / (math.pi * 0.062), abs=0.02)
    assert v["power_W"] == pytest.approx(pull * 0.1 / 0.7, abs=0.02)


def test_clamp_hand_calculation():
    v = values(expand("power-clamp"))
    assert v["base_h"] == 100 + v["pad_h"] - 80 - 20
    assert v["bottom_screw_N"] == pytest.approx(450 / 4 + 450 * 50 / (2 * 38), abs=0.1)
    assert v["fix_screw_N"] == pytest.approx(450 / 4 + 450 * 50 / (2 * 2 * v["fix_x"]), abs=0.1)
    w, t = v["arm_w"], v["arm_t"]
    assert v["arm_stress_MPa"] == pytest.approx(450 * 50 / ((w - 12.5) * t ** 2 / 6), abs=0.01)
    assert v["arm_deflection_mm"] == pytest.approx(450 * 50 ** 3 / (3 * 206000 * w * t ** 3 / 12), abs=1e-5)


def test_clamp_tall_press_point_uses_deep_counterbore():
    v = values(expand("power-clamp", work_height_mm=150))
    assert v["base_h"] == 76 and v["cyl_cbore_depth"] == 64


@pytest.mark.parametrize("name,change", [
    ("press-station", {"press_force_N": 12000}),        # 超过执行元件出力
    ("press-station", {"stroke_mm": 20}),               # 行程不够
    ("press-station", {"side_load_N": 100}),
    ("press-station", {"actuator_has_rear_mounting": False}),
    ("screwdriving-station", {"torque_Nm": 6}),         # 超过电批最大扭矩
    ("screwdriving-station", {"slide_stroke_mm": 30}),
    ("belt-conveyor", {"motor_rpm": 10}),
    ("belt-conveyor", {"needs_chain_drive": True}),
    ("power-clamp", {"rated_force_N": 320}),            # 裕量不足
    ("power-clamp", {"reach_mm": 30}),                  # 压块碰缸体
    ("power-clamp", {"air_loss_hazard": True}),         # 失压有危险且无自锁
    ("power-clamp", {"press_point_has_rigid_support": False}),
])
def test_stops_when_not_enough(name, change):
    with pytest.raises(CadError):
        expand(name, **change)


@pytest.mark.parametrize("name", NAMES)
def test_missing_purchased_parameter_reports(name):
    key = {"press-station": "actuator_force_N", "screwdriving-station": "tool_max_torque_Nm",
           "belt-conveyor": "motor_torque_Nm", "power-clamp": "rated_force_N"}[name]
    inputs = {k: v for k, v in MODULE_INPUTS[name].items() if k != key}
    with pytest.raises(CadError, match=key):
        modules.expand(name, inputs, prefix="T")


def test_clamp_with_self_lock_allows_hazard():
    assert expand("power-clamp", air_loss_hazard=True, has_self_lock=True)["parts"]


@pytest.mark.parametrize("word,name", [("press", "press-station"), ("screwdrive", "screwdriving-station"),
                                       ("convey", "belt-conveyor"), ("clamp", "power-clamp")])
def test_searchable_by_function(word, name):
    found = server.cad_find(word, kind="module")
    assert f"module/{name}" in [item["id"] for item in found["items"]]

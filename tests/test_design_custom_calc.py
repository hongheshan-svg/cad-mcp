"""custom 机构的受力、强度、行程校核：公式手算核对、几何绑定、能力对照、方案检查闭环。机构和数值均为虚构。"""
import copy

import pytest

import design_flow as flow

from cadmcp.design import check, confirm
from cadmcp.design.custom_calc import KINDS, evaluate_custom
from cadmcp.design.expand import expand_instance
from cadmcp.design.model import Concept, Instance
from cadmcp.errors import CadError
from test_design_project import call, env, findings, put, started, templates  # noqa: F401

ASSUMED = dict(origin="assumed", basis="测试")


def v(value, unit=""):
    return dict(value=value, unit=unit, **ASSUMED)


def bind(path, part="Arm_Bar"):
    return dict(part=part, path=path)


def calc_of(kind, inputs, criteria=(("stress_MPa", "<=", 150, "MPa"),), name="c"):
    rows = [dict(result=r, op=op, limit=v(x, u)) for r, op, x, u in criteria]
    return dict(name=name, kind=kind, inputs=inputs, criteria=rows)


def arm_part(thickness=12):
    return dict(name="Arm_Bar", part_no="ARM-02", title="推臂", material="45#", parameters=dict(T=thickness, spare=5),
                base=dict(type="extrude", thickness="T", profile=dict(shape="rect", width=150, height=40)))


def carriage():
    ref = lambda name, x: dict(name=name, origin=[x, 0, 20])
    return dict(name="Arm_Base", part_no="ARM-01", title="滑座", material="45#",
                base=dict(type="extrude", thickness=20, profile=dict(shape="rect", width=160, height=60)),
                references=[ref("CS_In", -30), ref("CS_Out", 20)])


def arm(thickness=12, **over):
    cantilever = calc_of("beam_cantilever", dict(
        load_N=v(120, "N"), length_mm=bind("base.profile.width"), width_mm=bind("base.profile.height"),
        thickness_mm=bind("base.thickness")),
        criteria=[("deflection_mm", "<=", 0.2, "mm")], name="arm")
    cantilever["criteria"].append(dict(result="stress_MPa", op="<=", safety_factor=v(2)))
    custom = dict(
        note="悬臂推臂", parts=[carriage(), arm_part(thickness)],
        assembly=dict(name="Arm_Asm", part_no="ARM-00", title="推臂组件", components=[
            dict(id="base", source="part:Arm_Base"),
            dict(id="bar", source="part:Arm_Bar", place=dict(to="base.CS_In"))]),
        drawings=[dict(model="Arm_Base"), dict(model="Arm_Bar")],
        ports=[dict(name="base_face", kind="mounting", ref="base.MP_Bottom", description="底面")],
        motions=[{"name": "push", "from": "base.CS_In", "to": "base.CS_Out", "states": {"in": 0, "out": 1},
                  "default": "in"}],
        action_points=[dict(name="tip", ref="bar.MP_Top", moves_with="push", function="push")],
        calcs=[cantilever])
    custom.update(over)
    covers = [dict(quantity="force", capability="derived.arm.load_N"),
              dict(quantity="stroke", capability="derived.push.travel_mm")]
    return dict(id="Push", template="custom", reason="无合适模板", custom=custom,
                serves=[dict(process="P2", function="push", covers=covers)])


def requirements():
    req = flow.requirements()
    req["processes"][1].update(functions=["push"], quantities=dict(
        force=dict(value=120, unit="N", **ASSUMED), stroke=dict(value=40, unit="mm", **ASSUMED)))
    return req


def design(instance):
    concept = flow.concept()
    concept["instances"][1] = instance
    concept["interfaces"] = [dict(a="Frame.top_face", b="Push.base_face", description="推臂装在支架顶面")]
    return concept


def expanded(instance):
    return expand_instance(Instance.model_validate(instance))


def run(kind, **values):
    """直接算一个通用公式（数值手填）。"""
    inputs = {name: v(x, unit) for name, (x, unit) in values.items()}
    result = "critical_load_N" if kind == "column_buckling" else "shear_MPa" if kind == "pin_joint" else "stress_MPa"
    unit = "N" if kind == "column_buckling" else "MPa"
    model = Instance.model_validate(arm(calcs=[calc_of(kind, inputs, [(result, "<=", 1e9, unit)])], motions=[],
                                        action_points=[])).custom
    return evaluate_custom(model, model.parts, {})["derived"]


mm, N = lambda x: (x, "mm"), lambda x: (x, "N")


def test_beam_formulas():
    # 悬臂 b=40 t=12 L=150 F=120：W=960，M=18000 → σ=18.75；I=5760 → δ=FL³/3EI=0.113774
    out = run("beam_cantilever", load_N=N(120), length_mm=mm(150), width_mm=mm(40), thickness_mm=mm(12))
    assert out["c.stress_MPa"] == pytest.approx(18.75)
    assert out["c.deflection_mm"] == pytest.approx(0.113774, rel=1e-5)
    # 简支 Φ10 L=200 F=100：M=5000，W=98.1748 → σ=50.9296；I=490.874 → δ=FL³/48EI=0.164819
    out = run("beam_simple", load_N=N(100), length_mm=mm(200), diameter_mm=mm(10))
    assert out["c.stress_MPa"] == pytest.approx(50.9296, rel=1e-5)
    assert out["c.deflection_mm"] == pytest.approx(0.164821, rel=1e-5)


def test_circular_plate_formulas():
    values = dict(pressure_MPa=(0.5, "MPa"), diameter_mm=mm(200), thickness_mm=mm(5), poisson=(0.3, ""))
    # q=0.5 a=100 t=5：固支 σ=3qa²/4t²=150，D=Et³/12(1-ν²)=2.35806e6 → δ=qa⁴/64D=0.331322
    out = run("plate_circular_clamped", **values)
    assert out["c.stress_MPa"] == pytest.approx(150)
    assert out["c.deflection_mm"] == pytest.approx(0.331311, rel=1e-4)
    # 简支 σ=3(3+ν)qa²/8t²=247.5，δ=固支 ×(5+ν)/(1+ν)
    out = run("plate_circular_simple", **values)
    assert out["c.stress_MPa"] == pytest.approx(247.5)
    assert out["c.deflection_mm"] == pytest.approx(0.331311 * 5.3 / 1.3, rel=1e-4)


def test_shaft_pin_and_column_formulas():
    # Φ20 M=50 T=100：σ=τ=63.662 → σeq=2×63.662
    out = run("shaft_combined", diameter_mm=mm(20), bending_Nm=(50, "N·m"), torque_Nm=(100, "N·m"))
    assert out["c.stress_MPa"] == pytest.approx(127.324, rel=1e-5)
    # Φ8 双剪 F=1000 承压长 10：τ=1000/(2×50.2655)=9.9472，挤压 12.5
    out = run("pin_joint", force_N=N(1000), diameter_mm=mm(8), bearing_length_mm=mm(10), shear_planes=(2, ""))
    assert out["c.shear_MPa"] == pytest.approx(9.9472, rel=1e-4) and out["c.bearing_MPa"] == pytest.approx(12.5)
    column = dict(force_N=N(1000), diameter_mm=mm(10), end_factor=(1, ""), yield_MPa=(235, "MPa"))
    # λ=200 > π√(2E/σs)=131.5：欧拉 π²E/λ²×A=3992.2
    out = run("column_buckling", length_mm=mm(500), **column)
    assert out["c.slenderness"] == pytest.approx(200)
    assert out["c.critical_load_N"] == pytest.approx(3992.2, rel=1e-4)
    # λ=40：Johnson 235−235²×1600/(4π²×206000)=224.135 → 17603.5
    out = run("column_buckling", length_mm=mm(100), **column)
    assert out["c.critical_load_N"] == pytest.approx(17603.5, rel=1e-4)


def test_existing_calculations_are_reused():
    out = run_library("bolt", dict(size=v("M6"), count=v(4), tension_N=v(1, "kN")), "tension_utilization", "")
    assert out["derived"]["c.preload_N"] == pytest.approx(0.7 * 640 * 20.1, abs=1)
    assert set(out["unlinked"]) == {"c.size", "c.count"}
    out = run_library("cylinder", dict(force_N=v(120, "N")), "output_N", "N")
    # 理论缸径 20.9 → 25 缸，出力 0.5×π×25²/4
    assert out["derived"]["c.output_N"] == pytest.approx(245.4, abs=0.1)
    assert {"guide_unit", "gripper_grip", "strap_clamp", "screw_drive", "belt_drive"} <= set(KINDS)


def run_library(kind, inputs, result, unit):
    model = Instance.model_validate(arm(calcs=[calc_of(kind, inputs, [(result, "<=", 1e9, unit)])])).custom
    return evaluate_custom(model, model.parts, {})


def test_bound_geometry_follows_the_spec_and_unbound_is_marked():
    thick, thin = expanded(arm()), expanded(arm(8))
    assert thick["derived"]["arm.deflection_mm"] == pytest.approx(0.113774, rel=1e-5)
    assert thin["derived"]["arm.deflection_mm"] == pytest.approx(0.113774 * (12 / 8) ** 3, rel=1e-5)
    assert all(c["passed"] for c in thick["checks"]) and not all(c["passed"] for c in thin["checks"])
    assert thick["unlinked"] == [] and thick["derived"]["push.travel_mm"] == 50
    assert {leaf["moves_with"] for leaf in thick["leaves"]} == {None, "push"} and "tip" in thick["action_points"]
    calcs = arm()["custom"]["calcs"]
    calcs[0]["inputs"]["thickness_mm"] = v(12, "mm")
    assert expanded(arm(calcs=calcs))["unlinked"] == ["arm.thickness_mm"]


@pytest.mark.parametrize("change,words", [
    (dict(load_N=bind("base.thickness")), "只有几何量"),
    (dict(thickness_mm=bind("parameters.spare")), "没有被零件几何引用"),
    (dict(thickness_mm=bind("base.nothing")), "不是模型里的"),
    (dict(load_N=v(1, "mm")), "单位须为"),
    (dict(extra_mm=v(1, "mm")), "没有输入")])
def test_bad_inputs_stop_expansion(change, words):
    calcs = arm()["custom"]["calcs"]
    calcs[0]["inputs"].update(change)
    with pytest.raises(CadError) as caught:
        expanded(arm(calcs=calcs))
    assert words in caught.value.message


def test_material_without_library_strength_needs_sourced_value():
    part = dict(arm_part(), material="SUS304")
    with pytest.raises(CadError) as caught:
        expanded(arm(parts=[carriage(), part]))
    assert "inputs.E_MPa" in caught.value.message


def test_old_custom_is_unchanged_and_new_fields_round_trip():
    old = arm()
    for key in ("motions", "action_points", "calcs"):
        del old["custom"][key]
    out = expanded(old)
    assert out["checks"] == [] and out["derived"] == {} and "leaves" not in out and "unlinked" not in out
    model = Instance.model_validate(old)
    assert not {"motions", "action_points", "calcs"} & model.model_dump(mode="json")["custom"].keys()
    again = Instance.model_validate(Instance.model_validate(arm()).model_dump(mode="json"))
    assert again == Instance.model_validate(arm())


def concept_findings(instance, quantities=("force", "stroke")):
    from cadmcp.design.model import Requirements

    req = requirements()
    req["processes"][1]["quantities"] = {k: x for k, x in req["processes"][1]["quantities"].items() if k in quantities}
    out = check.Findings()
    check._concept(out, Requirements.model_validate(req), Concept.model_validate(design(instance)),
                   {"F2#P1"}, {}, {}, True)
    return {f["code"]: f for f in out}


def test_missing_calculation_or_motion_is_pending(templates):
    found = concept_findings(arm(calcs=[], motions=[], action_points=[]))
    assert "没有同类载荷的计算" in found["custom_unchecked"]["message"] and "没有 motions" in found["custom_unchecked"]["message"]
    assert found["custom_unchecked"]["level"] == "pending" and "capability_unresolved" in found
    assert "custom_unchecked" not in concept_findings(arm())


def test_failed_calculation_cannot_cover(templates):
    found = concept_findings(arm(8))
    assert found["calc_failed"]["level"] == "error" and "arm.deflection_mm" in found["calc_failed"]["message"]
    assert "校核不通过" in found["capability_unresolved"]["message"]


def test_requirements_to_checked_concept_then_thinner_plate_fails(env):
    started(env, requirements())
    assert flow.approve(env / "ws", "Demo", "requirements") == 0
    assert put("stations", flow.stations())["ok"]
    first = put("concept", design(arm()))
    assert first["ok"], first
    rows = findings()
    assert not [f for f in rows if f["level"] == "error"], rows
    codes = {f["code"] for f in rows}
    assert {"custom_mechanism", "custom_calculation", "capability_declared", "assumed_value"} <= codes
    assert not {"capability_unresolved", "custom_unchecked", "calc_geometry_unlinked"} & codes
    assert put("concept", design(arm(8)), first["digest"])["ok"]
    failed = findings("calc_failed")
    assert failed and failed[0]["level"] == "error" and failed[0]["fix"]


def small_calc(load=1, **extra):
    """与工艺无关的小载荷梁计算。"""
    row = calc_of("beam_simple", dict(load_N=v(load, "N"), length_mm=bind("base.profile.width"),
                                      width_mm=bind("base.profile.height"), thickness_mm=bind("base.thickness")))
    return dict(row, **extra)


def test_unrelated_or_small_load_does_not_clear(templates):
    mass = calc_of("cylinder", dict(load_kg=v(1, "kg")), [("output_N", ">=", 1, "N")])
    for calcs in ([small_calc()], [mass]):
        found = concept_findings(arm(calcs=calcs))
        assert found["calc_load_too_small"]["level"] == "error" and "120 N" in found["calc_load_too_small"]["message"]
        assert "不小于工艺值" in found["calc_load_too_small"]["fix"]
    # 没有同类载荷：扭矩算不了力
    shaft = calc_of("shaft_combined", dict(diameter_mm=v(20, "mm"), torque_Nm=v(500, "N·m")))
    found = concept_findings(arm(calcs=[shaft]))
    assert "没有同类载荷" in found["custom_unchecked"]["message"] and "calc_load_too_small" not in found
    # 质量按重力换算：13 kg ≈ 127.5 N 够 120 N
    found = concept_findings(arm(calcs=[calc_of("cylinder", dict(load_kg=v(13, "kg")),
                                                [("output_N", ">=", 1, "N")])]))
    assert not {"calc_load_too_small", "custom_unchecked"} & found.keys()


def test_share_counts_and_must_be_confirmed(templates):
    found = concept_findings(arm(calcs=[small_calc(30, share=v(4))]))
    assert "calc_load_too_small" not in found and "分担数 4" in found["calc_load_shared"]["message"]
    assert confirm.classify(found["calc_load_shared"]) == "confirm"
    assert "calc_load_too_small" in concept_findings(arm(calcs=[small_calc(30, share=v(3))]))
    with pytest.raises(CadError):
        expanded(arm(calcs=[small_calc(30, share=v(0.5))]))


def test_stroke_against_motion(templates):
    short = [{"name": "push", "from": "base.CS_In", "to": "base.CS_Out", "states": {"in": 0}, "default": "in"}]
    base = carriage()
    base["references"][1]["origin"] = [0, 0, 20]  # 行程 30 < 40
    found = concept_findings(arm(parts=[base, arm_part()], motions=short), quantities=("stroke",))
    assert found["motion_stroke_too_small"]["level"] == "error"
    from cadmcp.design.model import Requirements
    req = requirements()
    req["processes"][1]["quantities"] = dict(part_length=dict(value=40, unit="mm", **ASSUMED))
    out = check.Findings()
    item = Concept.model_validate(design(arm(parts=[base, arm_part()], motions=short))).instances[1]
    check._custom_unchecked(out, {p.id: p for p in Requirements.model_validate(req).processes}, item,
                            expand_instance(item), "x")
    rows = {f["code"]: f for f in out}
    assert "无法判定" in rows["custom_unchecked"]["message"] and "motion_stroke_too_small" not in rows


def test_rotary_motion_in_custom(templates):
    """回转运动没有 travel_mm：能展开，转角可核对，也不能冒充直线行程。"""
    from cadmcp.design.model import Requirements

    turn = [{"name": "push", "kind": "rotary", "from": "base.CS_In", "angle_deg": 90,
             "states": {"in": 0, "out": 1}, "default": "in"}]
    instance = arm(motions=turn)
    item = Concept.model_validate(design(instance)).instances[1]
    assert expand_instance(item)["derived"]["push.angle_deg"] == pytest.approx(90)

    def message(**quantities):
        req = requirements()
        req["processes"][1]["quantities"] = quantities
        out = check.Findings()
        check._custom_unchecked(out, {p.id: p for p in Requirements.model_validate(req).processes}, item,
                                expand_instance(item), "x")
        return next((f["message"] for f in out if f["code"] == "custom_unchecked"), "")

    assert not message(turn=dict(value=90, unit="°", **ASSUMED))
    assert "最大转角 90" in message(turn=dict(value=120, unit="°", **ASSUMED))
    assert "没有 motions" in message(stroke=dict(value=40, unit="mm", **ASSUMED))


def test_strength_criteria_required(templates):
    only_load = small_calc(120)
    only_load["criteria"] = [dict(result="load_N", op=">=", limit=v(1, "N"))]
    found = concept_findings(arm(calcs=[only_load]))
    assert "没有强度判据" in found["calc_strength_missing"]["message"]
    assert confirm.classify(found["calc_strength_missing"]) == "confirm"
    pin = calc_of("pin_joint", dict(force_N=v(200, "N"), diameter_mm=v(8, "mm"), bearing_length_mm=v(10, "mm"),
                                    shear_planes=v(1)), [("shear_MPa", "<=", 80, "MPa")])
    message = concept_findings(arm(calcs=[pin]))["calc_strength_missing"]["message"]
    assert "挤压" in message and "缺剪切" not in message
    assert "calc_strength_missing" not in concept_findings(arm())


@pytest.mark.parametrize("thickness,strength", [(12, 235), (16, 235), (20, 225), (50, 215)])
def test_q235_yield_by_thickness(thickness, strength):
    part = dict(arm_part(thickness), material="Q235")
    out = expanded(arm(parts=[carriage(), part]))
    limit = next(c["limit"] for c in out["checks"] if c["name"] == "arm.stress_MPa")
    assert limit == pytest.approx(strength / 2)


def test_q235_unknown_thickness_uses_215():
    calcs = arm()["custom"]["calcs"]
    for name, value in (("length_mm", 150), ("width_mm", 40), ("thickness_mm", 12)):
        calcs[0]["inputs"][name] = v(value, "mm")
    calcs[0]["material"] = None
    out = expanded(arm(parts=[dict(carriage(), material="Q235"), dict(arm_part(), material="Q235")], calcs=calcs, motions=[],
                       action_points=[]))
    assert "未能确定" in out["calculations"][0]

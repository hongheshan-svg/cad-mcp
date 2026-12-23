"""自拟机构（custom）的受力、强度、行程校核。与 CAD 无关。

计算全部由本模块执行，不接受提交方给结果。可用的 kind：

- 复用 ``calc``：cylinder、screw_drive、belt_drive、bolt；
- 复用 ``fixture_calc``：guide_unit（双导杆导向单元）、gripper_grip（夹持）、strap_clamp（螺旋压板）；
- 通用基本式（本模块）：beam_cantilever、beam_simple、plate_circular_clamped、plate_circular_simple、
  shaft_combined、pin_joint、column_buckling。

公式出处为公开的材料力学、机械设计教材基本式（Timoshenko《材料力学》《板壳理论》、Shigley
《Mechanical Engineering Design》）。小变形、线弹性、等截面，不含应力集中、疲劳和动载系数。

几何量（板厚、直径、跨度等）应绑定到本机构规格的实际数值；手填的记为“未与模型关联”。
"""
from __future__ import annotations

import inspect
import math
from dataclasses import dataclass
from typing import Any, Callable

from .. import calc, fixture_calc, materials
from ..errors import SPEC_INVALID, CadError
from ..expr import evaluate
from ..ir import PartSpec
from ..ir.resolve import resolve_part
from .workbook import convert, unit_name

_SUFFIXES = (("_kgm2", "kg·m²"), ("_deg", "°"), ("_Nm", "N·m"), ("_MPa", "MPa"), ("_mm_s", "mm/s"), ("_mm", "mm"), ("_kg", "kg"),
             ("_N", "N"), ("_J", "J"), ("_W", "W"), ("_s", "s"))
_NAMED_UNITS = {"rpm": "rpm", "pv": "MPa·m/s", "bore": "mm", "rod": "mm", "stroke": "mm"}


def unit_of(name: str) -> str:
    return _NAMED_UNITS.get(name) or next((u for s, u in _SUFFIXES if name.endswith(s)), "")


@dataclass(frozen=True)
class Kind:
    run: Callable[[dict[str, Any]], dict[str, float]]
    inputs: tuple[str, ...]  # 全部可用输入
    geometry: tuple[str, ...]  # 须绑定到模型的几何量
    text: tuple[str, ...] = ()  # 取字符串的输入
    note: str = ""


def _fail(message: str) -> CadError:
    return CadError(SPEC_INVALID, message)


def _need(p: dict, *names: str) -> list[float]:
    if missing := [n for n in names if n not in p]:
        raise _fail(f"缺少输入 {missing}")
    for n in names:
        if p[n] <= 0:
            raise _fail(f"{n} 须为正数")
    return [p[n] for n in names]


def _section(p: dict) -> tuple[float, float]:
    """(惯性矩 I, 抗弯截面系数 W)。圆（管）截面给 diameter_mm[, inner_diameter_mm]；矩形给 width_mm、thickness_mm
    （thickness 为受弯方向）。"""
    if "diameter_mm" in p:
        if {"width_mm", "thickness_mm"} & p.keys():
            raise _fail("diameter_mm 与 width_mm/thickness_mm 只能给一种截面")
        d, = _need(p, "diameter_mm")
        inner = p.get("inner_diameter_mm", 0.0)
        if not 0 <= inner < d:
            raise _fail("inner_diameter_mm 须小于 diameter_mm")
        inertia = math.pi * (d ** 4 - inner ** 4) / 64
        return inertia, inertia / (d / 2)
    b, t = _need(p, "width_mm", "thickness_mm")
    return b * t ** 3 / 12, b * t ** 2 / 6


def _beam(moment_factor: float, deflection_factor: float):
    def run(p: dict) -> dict[str, float]:
        load, length, young = _need(p, "load_N", "length_mm", "E_MPa")
        inertia, modulus = _section(p)
        return dict(load_N=load, stress_MPa=load * length * moment_factor / modulus,
                    deflection_mm=load * length ** 3 / (deflection_factor * young * inertia))
    return run


def _plate(clamped: bool):
    def run(p: dict) -> dict[str, float]:
        q, d, t, young, nu = _need(p, "pressure_MPa", "diameter_mm", "thickness_mm", "E_MPa", "poisson")
        if nu >= 0.5:
            raise _fail("poisson 须小于 0.5")
        a = d / 2
        rigidity = young * t ** 3 / (12 * (1 - nu ** 2))
        if clamped:
            stress, deflection = 0.75 * q * a ** 2 / t ** 2, q * a ** 4 / (64 * rigidity)
        else:
            stress = 3 * (3 + nu) * q * a ** 2 / (8 * t ** 2)
            deflection = (5 + nu) * q * a ** 4 / (64 * (1 + nu) * rigidity)
        return dict(pressure_MPa=q, stress_MPa=stress, deflection_mm=deflection)
    return run


def _shaft(p: dict) -> dict[str, float]:
    d, = _need(p, "diameter_mm")
    bending, torque = p.get("bending_Nm", 0.0), p.get("torque_Nm", 0.0)
    if min(bending, torque) < 0 or not (bending or torque):
        raise _fail("bending_Nm、torque_Nm 不能为负且至少一项大于 0")
    sigma = 32 * bending * 1000 / (math.pi * d ** 3)
    tau = 16 * torque * 1000 / (math.pi * d ** 3)
    return dict(bending_Nm=bending, torque_Nm=torque, bending_stress_MPa=sigma, shear_stress_MPa=tau,
                stress_MPa=math.sqrt(sigma ** 2 + 3 * tau ** 2))


def _pin(p: dict) -> dict[str, float]:
    force, d, length, planes = _need(p, "force_N", "diameter_mm", "bearing_length_mm", "shear_planes")
    if planes not in (1, 2):
        raise _fail("shear_planes 只能是 1（单剪）或 2（双剪）")
    return dict(load_N=force, shear_MPa=force / (planes * math.pi * d ** 2 / 4), bearing_MPa=force / (d * length))


def _column(p: dict) -> dict[str, float]:
    force, length, factor, young, yield_mpa = _need(p, "force_N", "length_mm", "end_factor", "E_MPa", "yield_MPa")
    if "diameter_mm" in p:
        inertia, _ = _section(p)
        inner = p.get("inner_diameter_mm", 0.0)
        area = math.pi * (p["diameter_mm"] ** 2 - inner ** 2) / 4
    else:
        b, t = _need(p, "width_mm", "thickness_mm")
        area, inertia = b * t, max(b, t) * min(b, t) ** 3 / 12  # 绕弱轴失稳
    slender = factor * length / math.sqrt(inertia / area)
    if slender >= math.pi * math.sqrt(2 * young / yield_mpa):
        critical = math.pi ** 2 * young / slender ** 2  # 欧拉
    else:
        critical = yield_mpa - yield_mpa ** 2 * slender ** 2 / (4 * math.pi ** 2 * young)  # Johnson 抛物线
    return dict(load_N=force, critical_load_N=critical * area, safety_factor=critical * area / force,
                slenderness=slender, stress_MPa=force / area)


def _library_calc(kind: str):
    def run(p: dict) -> dict[str, float]:
        report = calc.run(kind, p)
        out = {k: v for k, v in {**report["selection"], **report["result"]}.items()
               if isinstance(v, (int, float))}
        out["_warnings"] = report["warnings"]
        return out
    return run


def _fixture(function: Callable):
    names = tuple(inspect.signature(function).parameters)

    def run(p: dict) -> dict[str, float]:
        if missing := [n for n in names if n not in p]:
            raise _fail(f"缺少输入 {missing}")
        return dict(function(**p))
    return run, names


_SECTION = ("width_mm", "thickness_mm", "diameter_mm", "inner_diameter_mm")
KINDS: dict[str, Kind] = {
    "beam_cantilever": Kind(_beam(1.0, 3), ("load_N", "length_mm", "E_MPa", *_SECTION), ("length_mm", *_SECTION),
                            note="悬臂梁端部集中力：σ=F·L/W，δ=F·L³/(3EI)。根部按刚性固定，不计自重"),
    "beam_simple": Kind(_beam(0.25, 48), ("load_N", "length_mm", "E_MPa", *_SECTION), ("length_mm", *_SECTION),
                        note="简支梁跨中集中力：σ=F·L/(4W)，δ=F·L³/(48EI)。单向受弯的矩形板可取板宽作梁宽；不计自重"),
    "plate_circular_clamped": Kind(_plate(True), ("pressure_MPa", "diameter_mm", "thickness_mm", "E_MPa", "poisson"),
                                   ("diameter_mm", "thickness_mm"),
                                   note="周边固支圆板均布压力（薄板小挠度）：σ=3qa²/(4t²)，δ=qa⁴/(64D)"),
    "plate_circular_simple": Kind(_plate(False), ("pressure_MPa", "diameter_mm", "thickness_mm", "E_MPa", "poisson"),
                                  ("diameter_mm", "thickness_mm"),
                                  note="周边简支圆板均布压力：σ=3(3+ν)qa²/(8t²)，δ=(5+ν)qa⁴/(64(1+ν)D)"),
    "shaft_combined": Kind(_shaft, ("diameter_mm", "bending_Nm", "torque_Nm"), ("diameter_mm",),
                           note="实心圆轴弯扭合成（第四强度理论）：σeq=√(σ²+3τ²)。不含键槽、轴肩应力集中和疲劳"),
    "pin_joint": Kind(_pin, ("force_N", "diameter_mm", "bearing_length_mm", "shear_planes"),
                      ("diameter_mm", "bearing_length_mm"),
                      note="销/螺栓受横向力：τ=F/(n·πd²/4)，挤压 σ=F/(d·l)。螺栓须用剪切面处的实际直径"),
    "column_buckling": Kind(_column, ("force_N", "length_mm", "end_factor", "E_MPa", "yield_MPa", *_SECTION),
                            ("length_mm", *_SECTION),
                            note="压杆稳定：柔度 λ≥π√(2E/σs) 用欧拉式，否则 Johnson 抛物线。理想直杆中心受压"),
}
_CALC_INPUTS = {
    "cylinder": (("force_N", "load_kg", "orientation", "friction", "pressure_MPa", "load_rate", "stroke_mm",
                  "speed_mm_s", "direction"), ("stroke_mm",), ("orientation", "direction")),
    "screw_drive": (("load_kg", "stroke_mm", "speed_mm_s", "lead_mm", "screw_diameter_mm", "screw_length_mm",
                     "accel_time_s", "dwell_s", "orientation", "safety_factor", "friction", "efficiency",
                     "max_inertia_ratio"),
                    ("stroke_mm", "screw_diameter_mm", "screw_length_mm"), ("orientation",)),
    "belt_drive": (("load_kg", "stroke_mm", "speed_mm_s", "pulley_pd_mm", "pulley_kg", "belt_kg", "accel_time_s",
                    "dwell_s", "orientation", "safety_factor", "friction", "efficiency", "max_inertia_ratio"),
                   ("stroke_mm", "pulley_pd_mm"), ("orientation",)),
    "bolt": (("size", "count", "grade", "tension_N", "shear_N", "friction", "preload_ratio", "safety_factor"),
             ("size", "count"), ("size", "grade")),
}
for _name, (_inputs, _geometry, _text) in _CALC_INPUTS.items():
    KINDS[_name] = Kind(_library_calc(_name), _inputs, _geometry, _text, "选型计算，见 cad_calc")
for _name, _function, _geometry, _text, _note in (
        ("guide_unit", fixture_calc.guided_unit_loads,
         ("pitch_mm", "gap_mm", "stroke_mm", "plate_mm", "rod_d_mm", "bush_mm"), ("orientation",),
         "双导杆导向单元全伸出载荷、挠度；导杆按钢"),
        ("gripper_grip", fixture_calc.gripper_grip,
         ("grip_length_mm", "pad_height_mm", "pad_width_mm", "finger_thickness_mm", "finger_width_mm"), (),
         "平行气爪摩擦夹持与手指强度；手指按 6061-T6"),
        ("strap_clamp", fixture_calc.strap_clamp,
         ("a_mm", "b_mm", "size", "strap_width_mm", "strap_thickness_mm", "slot_width_mm"), ("size",),
         "螺旋压板力与弯曲应力")):
    _run, _names = _fixture(_function)
    KINDS[_name] = Kind(_run, _names, _geometry, _text, _note)

# 每个输入的单位：按后缀，几个例外单列
_INPUT_UNITS = {"carried_kg": "kg", "speed_mm_s": "mm/s", "yield_MPa": "MPa"}


# 工艺载荷的量纲；自身质量（导杆、带轮、带）不算载荷
_DIMENSIONS = {"N": "force", "N·m": "torque", "kg": "mass"}
_SELF_MASS = {"rod_kg", "pulley_kg", "belt_kg"}
# 强度类计算须有的判据：每组里至少一个（结果, 方向）
_STRENGTH = {kind: (("stress_MPa", "<="),) for kind in
             ("beam_cantilever", "beam_simple", "plate_circular_clamped", "plate_circular_simple")}
_STRENGTH["shaft_combined"] = (("stress_MPa", "<="),)
_STRENGTH["column_buckling"] = (("safety_factor", ">="), ("critical_load_N", ">="))
_PIN = (("shear_MPa", "<=", "剪切"), ("bearing_MPa", "<=", "挤压"))


def _missing_strength(kind: str, criteria: list) -> str | None:
    given = {(c.result, c.op) for c in criteria}
    if kind == "pin_joint":
        absent = [f"{label}（{result} {op}）" for result, op, label in _PIN if (result, op) not in given]
        return "缺" + "、".join(absent) + "判据" if absent else None
    wanted = _STRENGTH.get(kind)
    if wanted and not given & set(wanted):
        return "没有强度判据（需要 " + " 或 ".join(f"{r} {op}" for r, op in wanted) + "）"
    return None


def input_unit(name: str) -> str:
    return _INPUT_UNITS.get(name) or unit_of(name)


def _quantity(value: float, have: str, want: str, where: str) -> float:
    have, want = unit_name(have), unit_name(want)
    if have == want:
        return value
    out = convert(value, have, want)
    if out is None:
        raise _fail(f"{where}: 单位须为 {want or '无（留空）'}，给的是 {have or '无'}")
    return out


class _Model:
    """本机构规格里可绑定的实际几何数值。"""

    def __init__(self, parts: list[dict], motions: dict[str, Any]):
        self.motions = motions
        self.parts: dict[str, tuple] = {}
        for raw in parts:
            spec, reads = PartSpec.model_validate(raw), set()
            self.parts[spec.name] = (spec, resolve_part(spec, parameter_reads=reads), reads)

    def value(self, bind: Any, where: str, *, text: bool) -> Any:
        if bind.motion is not None:
            if bind.motion not in self.motions:
                raise _fail(f"{where}: 本机构没有运动 {bind.motion!r}")
            if "travel_mm" not in self.motions[bind.motion]:
                raise _fail(f"{where}: 回转运动 {bind.motion!r} 没有直线行程，不能绑定到 mm 量")
            return self.motions[bind.motion]["travel_mm"]
        if bind.part not in self.parts:
            raise _fail(f"{where}: 本机构没有零件 {bind.part!r}，可用 {sorted(self.parts)}")
        spec, resolved, reads = self.parts[bind.part]
        head, *rest = bind.path.split(".")
        node: Any = None
        if head == "bbox" and rest in (["x"], ["y"], ["z"]):
            box = resolved.bbox
            node = getattr(box, rest[0] + "max") - getattr(box, rest[0] + "min")
        elif head == "thickness" and not rest:
            node = resolved.thickness
        elif head == "parameters" and len(rest) == 1:
            if rest[0] not in reads:
                raise _fail(f"{where}: 参数 {rest[0]!r} 没有被零件几何引用，不能当作模型尺寸")
            node = resolved.parameters[rest[0]]
        elif head in ("base", "features"):
            node = spec.model_dump(mode="json")[head]
            for key in rest:
                if isinstance(node, list):
                    if key == "count":
                        node = len(node)
                        continue
                    node = next((x for i, x in enumerate(node)
                                 if key == str(i) or isinstance(x, dict) and x.get("name") == key), None)
                else:
                    node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, str) and not text:
                node = evaluate(node, resolved.parameters)
        if text and isinstance(node, str):
            return node
        if text or isinstance(node, bool) or not isinstance(node, (int, float)):
            raise _fail(f"{where}: {bind.part}.{bind.path} 不是模型里的{'规格字符串' if text else '数值'}"
                        "（可用 base.*、features.<名>.*、parameters.<名>、bbox.x|y|z、thickness）")
        return float(node)

    def thickness(self, name: str | None, bound: set[str]) -> float | None:
        """取材料性能的零件厚度；有一个取不到就算取不到（按最不利处理）。"""
        names = {name} if name else bound
        values = [self.parts[n][1].thickness for n in names]
        return None if not values or None in values else max(values)

    def material(self, name: str | None, bound: set[str]) -> str | None:
        if name is not None:
            if name not in self.parts:
                raise _fail(f"material: 本机构没有零件 {name!r}")
            return self.parts[name][0].material
        found = {self.parts[n][0].material for n in (bound or self.parts)}
        return found.pop() if len(found) == 1 else None


def _one(item: Any, model: _Model) -> dict[str, Any]:
    kind = KINDS.get(item.kind)
    where = f"calcs.{item.name}"
    if kind is None:
        raise _fail(f"{where}: 未知计算 {item.kind!r}，可用 {sorted(KINDS)}")
    if unknown := sorted(set(item.inputs) - set(kind.inputs)):
        raise _fail(f"{where}: {item.kind} 没有输入 {unknown}，可用 {list(kind.inputs)}")
    params, bindings, unlinked, bound = {}, [], [], set()
    for name, row in item.inputs.items():
        at = f"{where}.inputs.{name}"
        text = name in kind.text
        if hasattr(row, "path"):  # 绑定
            if name not in kind.geometry:
                raise _fail(f"{at}: 只有几何量能绑定到模型（{list(kind.geometry)}）")
            params[name] = model.value(row, at, text=text)
            source = f"运动 {row.motion} 行程" if row.motion else f"{row.part}.{row.path}"
            bindings.append(f"{name}={params[name]}（{source}）")
            bound.update([row.part] if row.part else [])
            continue
        if text != isinstance(row.value, str):
            raise _fail(f"{at}: {'应是字符串' if text else '应是数值'}")
        params[name] = row.value if text else _quantity(row.value, row.unit, input_unit(name), at)
        if name in kind.geometry:
            unlinked.append(f"{item.name}.{name}")
    material = model.material(item.material, bound)
    young = materials.MECHANICAL.get(material, {}).get("E_MPa")
    strength = materials.yield_strength(material, model.thickness(item.material, bound))
    library: list[str] = []
    for name, found in (("E_MPa", None if young is None else (young, f"{material} 库内假设值")),
                        ("yield_MPa", strength)):
        if name in kind.inputs and name not in params:
            if found is None:
                raise _fail(f"{where}: 材料 {material or '未能确定（用 material 指定零件）'} 没有库内 {name}，"
                            f"请在 inputs.{name} 给带来源的值")
            params[name] = found[0]
            library.append(f"{name}={found[0]:g}（{found[1]}）")
    share = 1.0
    if item.share is not None:
        if isinstance(item.share.value, str) or item.share.value < 1 or item.share.unit:
            raise _fail(f"{where}.share: 应是不小于 1 的无单位数")
        share = item.share.value
    try:
        results = kind.run(params)
    except CadError as exc:
        raise _fail(f"{where}（{item.kind}）: {exc.message}") from None
    except (ArithmeticError, TypeError, ValueError, KeyError) as exc:
        raise _fail(f"{where}（{item.kind}）: 输入无法计算 {exc!r}") from None
    warnings = list(results.pop("_warnings", []))
    if not all(math.isfinite(v) for v in results.values()):
        raise _fail(f"{where}: 计算结果超出数值范围")
    checks = []
    for i, rule in enumerate(item.criteria):
        at = f"{where}.criteria[{i}]"
        if rule.result not in results:
            raise _fail(f"{at}: {item.kind} 没有结果 {rule.result!r}，可用 {sorted(results)}")
        unit = unit_of(rule.result)
        if rule.limit is not None:
            if isinstance(rule.limit.value, str):
                raise _fail(f"{at}.limit: 应是数值")
            limit = _quantity(rule.limit.value, rule.limit.unit, unit, at + ".limit")
        else:
            if unit != "MPa" or strength is None:
                raise _fail(f"{at}: 只有应力结果且材料 {material or '未定'} 有库内屈服强度时才能只给安全系数，请直接给 limit")
            factor = rule.safety_factor.value
            if isinstance(factor, str) or factor < 1 or rule.safety_factor.unit:
                raise _fail(f"{at}.safety_factor: 应是不小于 1 的无单位数")
            limit = strength[0] / factor
            library.append(f"许用 {limit:.6g} MPa = 屈服 {strength[0]:g}（{strength[1]}） / {factor:g}")
        actual = results[rule.result]
        margin = actual - limit if rule.op == ">=" else limit - actual
        checks.append(dict(name=f"{item.name}.{rule.result}", actual=round(actual, 6), op=rule.op,
                           limit=round(limit, 6), margin=round(margin, 6), unit=unit,
                           passed=margin >= -1e-9 * max(1.0, abs(limit))))
    if results.pop("pass", True) is False:
        checks.append(dict(name=f"{item.name}.pass", actual=0.0, op=">=", limit=1.0, margin=-1.0, unit="",
                           passed=False))
    loads = [(_DIMENSIONS[input_unit(n)], params[n]) for n in params
             if input_unit(n) in _DIMENSIONS and n not in _SELF_MASS]
    if item.kind.startswith("plate_"):
        loads.append(("force", params["pressure_MPa"] * math.pi * params["diameter_mm"] ** 2 / 4))
    weak = _missing_strength(item.kind, item.criteria)
    shared = None
    if item.share is not None:
        shared = f"{item.name} 按分担数 {share:g} 放大载荷比较（{item.share.basis}）"
    return dict(results=results, checks=checks, unlinked=unlinked, warnings=warnings, shared=shared,
                weak=weak and f"{item.name}（{item.kind}）{weak}",
                loads=[dict(calc=item.name, dimension=d, value=v, share=share) for d, v in loads],
                summary=f"{item.name}（{item.kind}：{kind.note}）"
                        + "；绑定 " + ("、".join(bindings) or "无")
                        + (("；" + "、".join(library)) if library else "")
                        + "；结果 " + "、".join(f"{k}={v:.6g}{unit_of(k)}" for k, v in results.items()))


def evaluate_custom(spec: Any, parts: list[dict], motions: dict[str, Any]) -> dict[str, Any]:
    """执行一个 custom 实例的全部计算。返回展开结果里与校核有关的部分。"""
    derived = {f"{name}.{key}": abs(row[key]) for name, row in motions.items()
               for key in ("travel_mm", "angle_deg") if key in row}
    checks, unlinked, report, loads, weak, shared = [], [], [], [], [], []
    if spec.calcs:
        model = _Model(parts, motions)
        for item in spec.calcs:
            if item.name in motions:
                raise _fail(f"calcs.{item.name}: 与运动重名")
            out = _one(item, model)
            derived.update({f"{item.name}.{k}": float(v) for k, v in out["results"].items()})
            checks += out["checks"]
            unlinked += out["unlinked"]
            loads += out["loads"]
            weak += [out["weak"]] if out["weak"] else []
            shared += [out["shared"]] if out["shared"] else []
            report.append(out["summary"] + "".join(f"；注意：{w}" for w in out["warnings"]))
    return dict(derived=derived, checks=checks, unlinked=unlinked, calculations=report, loads=loads,
                weak=weak, shared=shared)

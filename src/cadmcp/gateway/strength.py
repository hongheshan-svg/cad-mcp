"""自制零件的强度核算：每件都要有交代，没算过或没通过不能签审、发布。

计算由 design/custom_calc 执行，几何量从当前规格取，所以改了尺寸会自动按新尺寸重算。
存为 <会话>/strength.json；给人看的写在 <项目文件夹>/强度核算.md。公式是等截面、线弹性的手算式，不是有限元。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from .. import materials
from ..design.custom_calc import _PIN, _STRENGTH, _Model, _one
from ..design.model import Bind, Calc
from ..errors import SPEC_INVALID, CadError
from ..ir.common import Strict
from .breakdown import Text
from .project_progress import _atomic_write

FILE = "strength.json"
TABLE = "强度核算.md"
# 对屈服强度的最低安全系数。平台自定的下限，不是标准值；公式不含应力集中、疲劳和冲击，所以不允许更低。
FLOOR, FLOOR_INJURY = 2.0, 4.0
KINDS = frozenset(_STRENGTH) | {"pin_joint"}
log = logging.getLogger("cadmcp")


class Strength(Strict):
    model: Text = Field(description="零件的 spec.name")
    status: Literal["calculated", "unloaded", "engineer"] = Field(
        description="calculated 用公式算；unloaded 不受力；engineer 公式不适用，交工程师核（签审时逐条确认）")
    load: Text = Field(description="最不利工况：力多大、方向、作用在哪、怎么来的；unloaded 写为什么不受力；engineer 写为什么算不了、要核什么")
    injury: bool = Field(description="断裂或变形会不会伤人（吊装、承人、有人靠近的运动件、压力件）；拿不准填 true")
    calcs: list[Calc] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def _matches(self):
        if (self.status == "calculated") != bool(self.calcs):
            raise ValueError("calculated 必须给 calcs，其他状态不能给")
        if self.status == "unloaded" and self.injury:
            raise ValueError("断了会伤人的零件不能按不受力处理，请 calculated 或 engineer")
        return self


def parse(params: dict[str, Any]) -> Strength:
    try:
        return Strength.model_validate(params)
    except ValidationError as exc:
        raise CadError(SPEC_INVALID, "强度核算填写有误：" + "；".join(
            f"{'.'.join(map(str, e['loc']))} {e['msg']}" for e in exc.errors()[:8]),
            hint="字段见 cad_calc 说明里的 part_strength") from exc


def _floor_problems(row: Strength, calc: Calc, known: tuple[float, str] | None, floor: float) -> list[str]:
    out = []
    for rule in calc.criteria:
        if rule.safety_factor is not None:
            value, need = rule.safety_factor.value, floor
        elif rule.result == "safety_factor":
            value, need = rule.limit.value, floor
        elif rule.result == "critical_load_N":
            out.append(f"{calc.name}：压杆请用 safety_factor >= {floor:g} 作判据")
            continue
        elif known and rule.result in ("stress_MPa", "shear_MPa", "bearing_MPa") and rule.limit.unit == "MPa":
            # 剪切按第四强度理论取 0.577 倍屈服
            value, need = known[0] * (.577 if rule.result == "shear_MPa" else 1) / rule.limit.value, floor
        else:
            continue
        if isinstance(value, str) or value < need - 1e-6:
            out.append(f"{calc.name}：安全系数 {value:.3g} 低于下限 {need:g}" + ("（断了会伤人）" if row.injury else ""))
    return out


def evaluate(row: Strength, spec: Any) -> dict[str, Any]:
    """按当前规格算一遍。problems 为空才算通过；notes 是要人核对的输入。"""
    out: dict[str, Any] = dict(model=row.model, status=row.status, load=row.load, injury=row.injury,
                               problems=[], notes=[], results=[])
    if row.status != "calculated":
        return out
    model = _Model([spec.model_dump(mode="json")], {})
    known = materials.yield_strength(spec.material, model.parts[spec.name][1].thickness)
    if not any(c.kind in KINDS for c in row.calcs):
        out["problems"].append(f"没有强度计算，至少要有一项：{'、'.join(sorted(KINDS))}")
    for calc in row.calcs:
        if not any(isinstance(v, Bind) and v.part == spec.name for v in calc.inputs.values()):
            out["problems"].append(f"{calc.name}：没有一个尺寸取自模型，用 {{part, path}} 绑定危险截面的尺寸")
        try:
            done = _one(calc, model)
        except CadError as exc:
            out["problems"].append(exc.message)
            continue
        out["results"].append(done["summary"])
        out["problems"] += [f"{c['name']} = {c['actual']:g}{c['unit']}，要求 {c['op']} {c['limit']:g}{c['unit']}"
                            for c in done["checks"] if not c["passed"]]
        out["problems"] += [done["weak"]] if done["weak"] else []
        out["problems"] += _floor_problems(row, calc, known, FLOOR_INJURY if row.injury else FLOOR)
        out["notes"] += done["warnings"] + ([done["shared"]] if done["shared"] else [])
        out["notes"] += [f"尺寸 {name} 是手填的，没有取自模型" for name in done["unlinked"]]
        given = [(k, v) for k, v in calc.inputs.items() if not isinstance(v, Bind)]
        given += [(f"{c.result} 许用值", c.limit or c.safety_factor) for c in calc.criteria]
        out["notes"] += [f"{calc.name}.{k} = {v.value}{v.unit}：{v.basis}" for k, v in given if v.origin != "calculated"]
    return out


def load(root: Path) -> dict[str, Strength]:
    try:
        rows = json.loads((root / FILE).read_text(encoding="utf-8"))
        return {name: Strength.model_validate(row) for name, row in rows.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):  # 读不出就当没算过，发布会拦下
        log.warning("读不出强度核算 %s", root / FILE, exc_info=True)
        return {}


def save(root: Path, row: Strength) -> None:
    rows = load(root) | {row.model: row}
    _atomic_write(root / FILE, {name: r.model_dump(mode="json") for name, r in sorted(rows.items())})


def markdown(results: list[dict[str, Any]], missing: list[str]) -> str:
    names = {"calculated": "已计算", "unloaded": "不受力", "engineer": "待工程师核"}
    lines = ["## 强度核算", "", "按等截面、线弹性公式计算，不是有限元；不含应力集中、疲劳和冲击。载荷和许用值请核对。"]
    for r in results:
        state = "❌ 没通过" if r["problems"] else "⚠️ 待工程师核" if r["status"] == "engineer" else f"✅ {names[r['status']]}"
        lines += ["", f"**{r['model']}**：{state}" + ("（断了会伤人）" if r["injury"] else ""), "", f"- 受力：{r['load']}"]
        lines += [f"- {text}" for text in r["results"]]
        lines += [f"- 没通过：{text}" for text in r["problems"]] + [f"- 请核对：{text}" for text in r["notes"]]
    if missing:
        lines += ["", f"还没核算：{'、'.join(missing)}"]
    return "\n".join(" ".join(line.splitlines()) for line in lines) + "\n"

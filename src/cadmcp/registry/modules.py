"""机构模板：一个目录描述一种机构，这里负责加载、校验、适用判定和展开成零件/装配/图纸规格。

目录内容：``module.yaml``（见 ModuleSpec）、规格模板 YAML、可选 ``sizing.py``。
模板里只有一种替换 ``${名字}``，其余计算用规格自带的 parameters 表达式。

整机总装用的几何（见 ``assembly_geometry``），矩阵一律 4×4、相对该实例的装配原点：

- 所有位姿都取运动比例 0（``motions.from`` 处）的位置。带 ``moves_with`` 的接口、作用点、叶子件
  在比例 f 时整体平移 ``axis × travel_mm × f``。
- ``hardware`` 声明的螺钉头和螺母另出叶子 ``<组件>/<孔特征>[序号]``（只含头部或螺母，杆部在孔内不计）。
  同一实例内部不互查，它们与被连接件的重叠不算碰撞。
- 接口（``frames``）的 +Z 是外法向；作用点（``action_points``）的 +Z 是作用方向（指向被作用的产品）。
- ``leaves`` 已经完整表示运动件，检查端只需处理 leaves，不要再按 section_mm、tip_mm 另加一次。
  库件只有一个外形框时：缸体叶子的框沿运动方向截到缸体前端（安装坐标系与前端凸台的最远处），不随动；
  杆另出一个叶子 ``<组件>#<运动名>``：截面为边长 section_mm 的正方形（绕 from 基准），沿运动方向
  从“缸体前端 − travel_mm”到“from 基准 + tip_mm”。向缸内多取一个行程，是为了伸出后露出的杆身不漏；
  缩回时这一段落在缸体框内（同一实例，不互相比较）。

注意：加载 ``sizing.py`` 等于在本进程执行其中的 Python 代码，因此只从包内目录或
显式标记为受信（``ModuleRoot(..., trusted=True)``）的目录加载。
"""
from __future__ import annotations

import hashlib
import importlib.util
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import Field, ValidationError, model_serializer, model_validator

from .. import calc, pneumatic_screen, standards
from ..errors import CHECKS_NOT_PASSED, DOC_NOT_FOUND, SPEC_INVALID, CadError
from ..expr import evaluate, evaluate_condition, resolve_parameters
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.assembly_resolve import apply, component_frames, motion_chain, ref_frame
from ..ir.common import Strict
from ..ir.resolve import ResolvedPart, resolve_part
from ..library import Library, example_note, is_example
from ..projects import mounted
from .model import Entry, digest

_NAME = r"^[A-Za-z][A-Za-z0-9_]*$"
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z][A-Za-z0-9_]*)\}")
_REF = r"^[A-Za-z][A-Za-z0-9_]*\.[A-Za-z][A-Za-z0-9_]*$"
_DECIMALS = 9


# ---------------- module.yaml ----------------
class InputSpec(Strict):
    name: str = Field(pattern=_NAME)
    type: Literal["number", "integer", "boolean", "string", "array"]
    unit: str = ""
    min: float | None = None
    max: float | None = None
    choices: list[str] | None = None
    required: bool = True
    default: float | str | bool | None = None
    optional: bool = Field(False, description="可不给且没有默认值：不给时没有这个变量，也不记入摘要和假设")
    description: str = Field(min_length=1)
    item_fields: list[InputSpec] | None = Field(None, description="type=array：每一项对象的字段，全部必填")
    min_items: int | None = Field(None, ge=1)
    max_items: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def _array(self):
        if self.type != "array":
            if self.item_fields is not None or self.min_items is not None or self.max_items is not None:
                raise ValueError(f"{self.name}: item_fields/min_items/max_items 只用于 type=array")
            return self
        if not self.item_fields or not self.required or any(v is not None for v in (self.min, self.max, self.choices)):
            raise ValueError(f"{self.name}: array 须给 item_fields、必填，且不带 min/max/choices")
        names = [f.name for f in self.item_fields]
        if len(set(names)) != len(names) or any(f.type == "array" or not f.required for f in self.item_fields):
            raise ValueError(f"{self.name}: item_fields 须名称不重复、不嵌套数组、全部必填")
        return self

    @model_validator(mode="after")
    def _consistent(self):
        # 有默认值的输入才允许不填；默认值会出现在展开结果的 assumptions 里。
        if self.optional:
            if self.required or self.default is not None:
                raise ValueError(f"{self.name}: optional inputs are not required and have no default")
        elif self.required != (self.default is None):
            raise ValueError(f"{self.name}: required inputs have no default, optional inputs need one")
        return self

    def schema(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "description": self.description}
        for key, value in (("minimum", self.min), ("maximum", self.max), ("enum", self.choices),
                           ("default", self.default), ("x-unit", self.unit or None),
                           ("minItems", self.min_items), ("maxItems", self.max_items)):
            if value is not None:
                out[key] = value
        if self.item_fields:
            out["items"] = {"type": "object", "additionalProperties": False,
                            "properties": {f.name: f.schema() for f in self.item_fields},
                            "required": [f.name for f in self.item_fields]}
        return out

    def _check_array(self, value: Any) -> list[dict[str, Any]]:
        if type(value) is not list:
            raise ValueError(f"{self.name} 应为数组，收到 {value!r}")
        if self.min_items is not None and len(value) < self.min_items:
            raise ValueError(f"{self.name} 至少 {self.min_items} 项，收到 {len(value)} 项")
        if self.max_items is not None and len(value) > self.max_items:
            raise ValueError(f"{self.name} 至多 {self.max_items} 项，收到 {len(value)} 项")
        fields = {f.name: f for f in self.item_fields}
        rows = []
        for i, row in enumerate(value):
            where = f"{self.name}[{i}]"
            if type(row) is not dict or set(row) != set(fields):
                raise ValueError(f"{where} 须为恰好含 {sorted(fields)} 的对象，收到 {row!r}")
            try:
                rows.append({k: f.check(row[k]) for k, f in fields.items()})
            except ValueError as exc:
                raise ValueError(f"{where}.{exc}") from None
        return rows

    def check(self, value: Any) -> Any:
        if self.type == "array":
            return self._check_array(value)
        ok = {"number": lambda v: type(v) in (int, float) and math.isfinite(v),
              "integer": lambda v: type(v) is int,
              "boolean": lambda v: type(v) is bool,
              "string": lambda v: type(v) is str}[self.type]
        if not ok(value):
            raise ValueError(f"{self.name} 应为 {self.type}，收到 {value!r}")
        if self.choices is not None and value not in self.choices:
            raise ValueError(f"{self.name} 只能取 {self.choices}，收到 {value!r}")
        if self.min is not None and value < self.min:
            raise ValueError(f"{self.name}={value:g}{self.unit} 低于下限 {self.min:g}，差 {self.min - value:g}")
        if self.max is not None and value > self.max:
            raise ValueError(f"{self.name}={value:g}{self.unit} 超过上限 {self.max:g}，超 {value - self.max:g}")
        return value


_Finite = Annotated[float, Field(allow_inf_nan=False)]
_Normal = Annotated[list[_Finite], Field(min_length=3, max_length=3)]


def _unit(vector: Sequence[float], where: str) -> list[float]:
    length = math.hypot(*vector)
    if not math.isfinite(length) or length < 1e-9:
        raise ValueError(f"{where}: 法向不能是零向量")
    return [v / length for v in vector]


class HoleRef(Strict):
    """接口上的安装孔：装配组件里某个零件的孔特征。"""
    component: str
    feature: str
    screw: str = Field(min_length=1)


class PortSpec(Strict):
    name: str = Field(pattern=_NAME)
    kind: Literal["mounting", "output", "interface"]
    ref: str = Field(pattern=_REF, description="装配里的 <组件id>.<基准名>")
    description: str = Field(min_length=1)
    normal: _Normal | None = Field(None, description="外法向，基准局部坐标（CS 基准用它自己的轴；面/轴/点基准没有转角，"
                                   "即所属零件坐标）。缺省：面基准取面的方向，其他取基准 +Z")
    dof: Literal["fixed", "planar"] | None = Field(None, description="缺省：面基准 planar，其他 fixed")
    capacity: Literal["one", "many"] | None = Field(None, description="缺省 one")
    moves_with: str | None = Field(None, description="随哪个运动移动")
    holes: HoleRef | list[HoleRef] | str | None = Field(None, description="字符串只能是整个 ${变量}，取出孔引用列表")
    thread: str | None = Field(None, pattern=r"^(M\d+(\.\d+)?([×x]\d+(\.\d+)?)?|\$\{[A-Za-z]\w*\})$",
                               description="本接口是螺纹连接时的规格，如 M10×1.25")
    surface_mm: Annotated[list[float | str], Field(min_length=2, max_length=2)] | None = Field(
        None, description="需要的安装面尺寸，沿接口坐标系 X、Y")

    @model_validator(mode="after")
    def _direction(self):
        if self.normal is not None:
            _unit(self.normal, f"ports.{self.name}.normal")
        if self.holes == []:
            self.holes = None
        return self

    @model_serializer(mode="wrap")
    def _sparse(self, handler):
        # 未用的可选字段不输出，旧模板和旧方案的数据与摘要不变。
        return {k: v for k, v in handler(self).items() if v is not None}


class MotionSpec(Strict):
    name: str = Field(pattern=_NAME)
    kind: Literal["linear", "rotary"] = "linear"
    start: str = Field(alias="from", pattern=_REF, description="比例 0 处的基准 <组件id>.<基准名>；"
                       "回转运动时它的原点在回转轴上、+Z 为回转轴（右手定则为正转向）")
    to: str | None = Field(None, pattern=_REF, description="直线运动：比例 1 处的基准，与 from 同一组件；回转运动不给")
    angle_deg: float | str | None = Field(None, description="回转运动从比例 0 到 1 转过的角度，带符号，绝对值不超过 360")
    states: dict[str, Annotated[float, Field(ge=0, le=1)] | str] = Field(min_length=1,
                                                                       description="字符串只能是整个 ${变量}")
    default: str
    rides_on: str | None = Field(None, pattern=_NAME, description="串联：本运动整个装在该运动的运动件上（如 Z 轴骑在 X 轴上）。"
                                 "from 基准须在随该运动移动的组件上，基准位置按上级运动处于比例 0 给出")
    section_mm: float | str | None = Field(None, description="运动杆包络的正方形截面边长")
    tip_mm: float | str | None = Field(None, description="from 基准沿运动方向到杆尖的长度")

    @model_validator(mode="after")
    def _consistent(self):
        if self.default not in self.states:
            raise ValueError(f"motions.{self.name}.default: {self.default!r} 不在 states {sorted(self.states)} 里")
        if self.kind == "rotary":
            if self.to is not None or self.angle_deg is None or self.section_mm is not None or self.tip_mm is not None:
                raise ValueError(f"motions.{self.name}: 回转运动只给 from 和 angle_deg，不给 to、section_mm、tip_mm")
            return self
        if self.angle_deg is not None:
            raise ValueError(f"motions.{self.name}.angle_deg: 只用于回转运动")
        if self.to is None or self.start.partition(".")[0] != self.to.partition(".")[0] or self.start == self.to:
            raise ValueError(f"motions.{self.name}.to: 须是与 from 同一组件的另一个基准")
        if (self.section_mm is None) != (self.tip_mm is None):
            raise ValueError(f"motions.{self.name}: section_mm 与 tip_mm 须同时给出")
        return self

    @model_serializer(mode="wrap")
    def _sparse(self, handler):
        # 未用的可选目标字段不出现在数据里，旧模板的目录内容不变。
        return {k: v for k, v in handler(self).items() if not (k in ("angle_deg", "to", "rides_on") and v is None)}


class ActionPointSpec(Strict):
    name: str = Field(pattern=_NAME)
    ref: str = Field(pattern=_REF)
    normal: _Normal | None = Field(None, description="作用方向（指向被作用的产品），基准局部坐标，缺省同 ports.normal")
    moves_with: str | None = None
    function: str = Field(min_length=1)

    @model_validator(mode="after")
    def _direction(self):
        if self.normal is not None:
            _unit(self.normal, f"action_points.{self.name}.normal")
        return self


class AdjustSpec(Strict):
    port: str
    axes: list[Literal["x", "y", "z"]] = Field(min_length=1, description="接口坐标系的可调方向")
    range_mm: float = Field(gt=0, allow_inf_nan=False, description="各方向 ± 可调量")

    @model_validator(mode="after")
    def _unique(self):
        if len(set(self.axes)) != len(self.axes):
            raise ValueError(f"adjust.{self.port}.axes 重复")
        return self


class DerivedSpec(Strict):
    name: str = Field(pattern=_NAME)
    expr: str
    unit: str = ""
    description: str = Field(min_length=1)


class SelectSpec(Strict):
    """外购件选择或选型计算。结果字段以 ``<name>_<字段>`` 进入变量表。"""
    name: str = Field(pattern=_NAME)
    func: str = Field(description="FUNCTIONS 里的名称，或 sizing:<函数名>")
    args: dict[str, float | str] = {}
    when: list[str] | None = Field(None, description="给了其中任一可选输入才调用；否则用 otherwise")
    otherwise: dict[str, Any] = Field({}, description="跳过时以 <name>_<键> 进入变量表的值，不记入 selected")


class CheckSpec(Strict):
    name: str = Field(min_length=1)
    left: str
    op: Literal[">=", "<="]
    right: str
    unit: str = ""


class HardwareSpec(Strict):
    """只进明细表、没有建实体的螺钉头和螺母：按所连接的孔给出包络叶子。"""
    code: str = Field(description="库编码，可用 ${变量}")
    component: str
    feature: str = Field(description="孔特征名；安装接口展开的螺钉孔为 <mount名>_Screw")
    seat: Literal["entry", "exit"] = Field("entry", description="头部（螺母）所在端：孔口侧（沉孔坐在沉孔底）或通孔另一端")


class SpecFiles(Strict):
    parts: list[str] = Field(min_length=1)
    assembly: str
    drawings: list[str] = Field(min_length=1)


class ModuleSpec(Strict):
    entry: Entry
    inputs: list[InputSpec] = Field(min_length=1)
    ports: list[PortSpec] = []
    motions: list[MotionSpec] = []
    action_points: list[ActionPointSpec] = []
    adjust: list[AdjustSpec] = []
    select: list[SelectSpec] = []
    derived: list[DerivedSpec] = []
    checks: list[CheckSpec] = []
    acceptance: list[str] = Field(min_length=1, description="实物或模型验收时要核对的条件")
    assumptions: list[str] = []
    hardware: list[HardwareSpec] = []
    specs: SpecFiles

    @model_validator(mode="after")
    def _unique(self):
        if self.entry.kind != "module":
            raise ValueError("entry.id must start with module/")
        names = [i.name for i in self.inputs] + [s.name for s in self.select] + [d.name for d in self.derived]
        if dup := {n for n in names if names.count(n) > 1}:
            raise ValueError(f"duplicate names: {sorted(dup)}")
        for field in ("ports", "motions", "action_points"):
            rows = [r.name for r in getattr(self, field)]
            if dup := {n for n in rows if rows.count(n) > 1}:
                raise ValueError(f"{field} 名称重复: {sorted(dup)}")
        motions = {m.name for m in self.motions}
        rows = {m.name: {"rides_on": m.rides_on} for m in self.motions}
        for name in rows:
            try:
                motion_chain(rows, name)
            except ValueError as exc:
                raise ValueError(f"motions.{name}.rides_on: {exc}") from None
        for field in ("ports", "action_points"):
            for row in getattr(self, field):
                if row.moves_with is not None and row.moves_with not in motions:
                    raise ValueError(f"{field}.{row.name}.moves_with: 没有运动 {row.moves_with!r}")
        ports = {p.name for p in self.ports}
        for row in self.adjust:
            if row.port not in ports:
                raise ValueError(f"adjust.port: 没有接口 {row.port!r}")
        return self


# ---------------- 可引用的函数 ----------------
def _stop(message: str, code: str = CHECKS_NOT_PASSED, **details: Any) -> CadError:
    return CadError(code, message, details={"reasons": [message], **details})


def cylinder_from_library(library: Library, *, stroke_mm: float, thrust_N: float, pressure_MPa: float,
                          load_rate: float) -> dict[str, Any]:
    """从库里选单杆气缸：行程够且 P·A·η ≥ 所需推力（伸出侧，整缸径面积），取缸径最小、其次行程最短的。
    只选尺寸核对过的条目（properties.尺寸核对）；示例条目不参与。"""
    rows = []
    for code, item in library.items.items():
        match = re.fullmatch(r"Φ(\d+)×(\d+)", str(item.get("properties", {}).get("规格", "")))
        if item.get("design_role") != "pneumatic_cylinder" or not match \
                or "尺寸核对" not in item.get("properties", {}) or is_example(item):
            continue
        bore, stroke = int(match[1]), int(match[2])
        if bore not in calc.CYL_BORES:
            continue
        area = pneumatic_screen.single_rod_areas(bore, calc.CYL_BORES[bore])["push_area_mm2"]
        rows.append((bore, stroke, code, pressure_MPa * area * load_rate))
    if not rows:
        raise _stop("库里没有可识别缸径和行程的气缸（需要 design_role 和 properties.规格）")
    long_enough = [r for r in rows if r[1] >= stroke_mm]
    if not long_enough:
        longest = max(r[1] for r in rows)
        raise _stop(f"库里没有行程足够的气缸：需要 {stroke_mm:g} mm，最长 {longest} mm，差 {stroke_mm - longest:g} mm")
    fits = sorted(r for r in long_enough if r[3] >= thrust_N)
    if not fits:
        best = max(r[3] for r in long_enough)
        raise _stop(f"推力不足：需要 {thrust_N:g} N，行程 ≥{stroke_mm:g} mm 的库内气缸在 {pressure_MPa:g} MPa、"
                    f"负载率 {load_rate:g} 下最多 {best:.1f} N，差 {thrust_N - best:.1f} N")
    bore, stroke, code, available = fits[0]
    part = library.get(code)
    mount = library.items[code]["mount"]
    sizing = calc.run("cylinder", dict(force_N=thrust_N, pressure_MPa=pressure_MPa, load_rate=load_rate,
                                       orientation="vertical", stroke_mm=stroke))
    # 库坐标：安装面 z=0，缸体在 +z，活塞杆朝 -z
    rod = re.match(r"Φ(\d+)", str(part.properties.get("活塞杆", "")))
    if rod is None:
        raise _stop(f"{code} 没有登记活塞杆直径（properties.活塞杆），无法给出杆的运动包络")
    rod_retract = -part.references["CS_RodEnd"].origin[2]
    return dict(rod_dia=int(rod[1]), rod_am=-part.bbox.zmin - rod_retract,
                code=code, bore=bore, stroke=stroke, required_bore=sizing["result"]["required_bore_mm"],
                available_N=round(available, 1), body_width=part.bbox.size[0],
                rear_length=part.bbox.zmax, rod_retract=rod_retract,
                thread=mount["screw"], thread_depth=float(part.properties["螺孔深度"]))


def screw_from_library(library: Library, *, size: str, grip_mm: float, min_engagement_d: float,
                       max_engagement_mm: float) -> dict[str, Any]:
    """选最短的内六角螺钉：拧入长度 = 公称长度 − 夹持厚度，落在 [min_engagement_d·d, max_engagement_mm]。"""
    diameter = float(size[1:])
    lengths = {int(m[1]): code for code, item in library.items.items()
               if (m := re.fullmatch(rf"SHCS-{re.escape(size)}x(\d+)", code)) and not is_example(item)}
    fit = sorted(n for n in lengths if min_engagement_d * diameter <= n - grip_mm <= max_engagement_mm)
    if not fit:
        raise _stop(f"库里没有合适的 {size} 螺钉：夹持 {grip_mm:g} mm，拧入需 "
                    f"{min_engagement_d * diameter:g}–{max_engagement_mm:g} mm，库内长度 {sorted(lengths)}")
    length = fit[0]
    return dict(code=lengths[length], length=length, engagement=round(length - grip_mm, 3), dia=diameter)


def metric_holes(library: Library, *, size: str) -> dict[str, Any]:
    """公制螺钉的过孔和沉头孔尺寸（standards.METRIC）。"""
    diameter, depth = standards.counterbore(size)
    return dict(dia=float(size[1:]), clearance=standards.clearance(size), cbore_dia=diameter, cbore_depth=depth)


PLATE_STOCK_MM = (12, 15, 20, 25, 30)


def counterbore_plate(library: Library, *, size: str) -> dict[str, Any]:
    """开内六角沉孔的板取最薄档位：沉孔头下余厚不小于 d/2（与 base-plate 固定孔同一准则）。"""
    depth, floor = standards.counterbore(size)[1], float(size[1:]) / 2
    thickness = next((t for t in PLATE_STOCK_MM if t - depth >= floor - 1e-9), None)
    if thickness is None:
        raise _stop(f"{size} 沉孔深 {depth:g} mm、余厚至少 {floor:g} mm，超出板厚档位 {PLATE_STOCK_MM[-1]} mm")
    return dict(T=thickness, min_floor=floor)


FUNCTIONS = {"cylinder_from_library": cylinder_from_library, "screw_from_library": screw_from_library,
             "metric_holes": metric_holes, "counterbore_plate": counterbore_plate}


def reject_examples(library: Library, refs: Sequence[str]) -> None:
    """设计项目展开不接受示例件（library.yaml status: example）。refs 为库编码或库引用。"""
    codes = sorted({r.partition("?")[0] for r in refs if is_example(library.items.get(r.partition("?")[0]))})
    if codes:
        raise _stop("不能使用示例件：" + "；".join(f"{c}（{example_note(library.items[c])}）" for c in codes),
                    SPEC_INVALID)


def _library_refs(parts: Sequence[Mapping[str, Any]], assembly: Mapping[str, Any]) -> list[str]:
    refs = [f["item"] for p in parts for f in p.get("features", []) if f.get("feature") == "mount"]
    sources = [c.get("source", "") for c in assembly.get("components", [])]
    sources += [e.get("source", "") for e in assembly.get("bom_extras", [])]
    return refs + [s.removeprefix("lib:") for s in sources if s.startswith("lib:")]


# ---------------- 总装几何 ----------------
def _clean(values) -> list[float]:
    return [round(v, _DECIMALS) + 0.0 for v in values]


def _rotate(m, v) -> list[float]:
    return [sum(m[i][k] * v[k] for k in range(3)) for i in range(3)]


def _bad(field: str, message: str) -> CadError:
    message = f"{field}: {message}"
    return CadError(SPEC_INVALID, message, details={"reasons": [message], "field": field})


def _finite(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _bad(field, f"应为数值，收到 {value!r}") from None
    if type(value) is bool or not math.isfinite(number):
        raise _bad(field, f"应为数值，收到 {value!r}")
    return number


def _positive(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _bad(field, f"应为正数，收到 {value!r}") from None
    if type(value) is bool or not math.isfinite(number) or number <= 0:
        raise _bad(field, f"应为正数，收到 {value!r}")
    return number


class _Assembled:
    """装配的组件位姿和基准（全部在运动比例 0 处）。"""

    def __init__(self, library: Library, parts: Mapping[str, ResolvedPart], assembly: AssemblySpec,
                 specs: Mapping[str, PartSpec]):
        self.library, self.specs = library, specs
        self.components = {c.id: c for c in assembly.components}
        self.parts: dict[str, ResolvedPart] = {}
        self.lib: dict[str, Any] = {}
        references = {}
        for c in assembly.components:
            kind, _, ref = c.source.partition(":")
            if kind == "part" and ref in parts:
                self.parts[c.id] = parts[ref]
                references[c.id] = parts[ref].references
            elif kind == "lib":
                self.lib[c.id] = library.get(ref)
                references[c.id] = self.lib[c.id].references
            else:
                raise _bad(f"assembly.components.{c.id}.source", f"总装几何只支持 part: 和 lib:，收到 {c.source}")
        self.instances: list[tuple[str, str, list]] = [
            (iid, c.id, m) for iid, c, m in component_frames(assembly, resolve_parameters(assembly.parameters),
                                                             references)]
        self.matrices = {iid: m for iid, _, m in self.instances}
        self.references = references

    def datum(self, ref: str, field: str):
        """<组件>.<基准> → (组件 id, 组件矩阵, 基准)。阵列组件有多个实例，不能按组件名引用。"""
        component, _, name = ref.partition(".")
        if component not in self.components:
            raise _bad(field, f"组件 {component!r} 不存在，可用 {sorted(self.components)}")
        if component not in self.matrices:
            raise _bad(field, f"组件 {component!r} 是阵列，不能作接口或运动基准")
        references = self.references[component]
        if name not in references:
            raise _bad(field, f"{component} 没有基准 {name!r}，可用 {sorted(references)}")
        return component, self.matrices[component], references[name]

    def origin(self, ref: str, field: str) -> list[float]:
        _, m, datum = self.datum(ref, field)
        return list(apply(m, datum.origin))

    def frame(self, ref: str, normal: Sequence[float] | None, field: str) -> list[list[float]]:
        """原点在基准、Z 为给定法向、X 为所属件 +X 在该面的投影（平行时用 +Y）。"""
        _, m, datum = self.datum(ref, field)
        local = ref_frame(datum) if datum.kind == "csys" else None
        if normal is None:
            normal = datum.direction if datum.kind == "plane" and datum.direction else (0.0, 0.0, 1.0)
        z = _unit(_rotate(m, _rotate(local, normal) if local else normal), field)
        for column in (0, 1):
            x = [m[i][column] for i in range(3)]
            along = sum(a * b for a, b in zip(x, z))
            x = [a - along * b for a, b in zip(x, z)]
            if math.hypot(*x) > 1e-6:
                break
        x = _unit(x, field)
        y = [z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0]]
        origin = apply(m, datum.origin)
        return [*(_clean((x[i], y[i], z[i], origin[i])) for i in range(3)), [0.0, 0.0, 0.0, 1.0]]

    def holes(self, rows: Sequence[HoleRef], frame: list[list[float]], field: str) -> list[dict[str, Any]]:
        """孔轴线与接口面的交点（实例坐标）。孔须垂直于接口面，且开口在该面上或贯通。"""
        origin, normal = [frame[i][3] for i in range(3)], [frame[i][2] for i in range(3)]
        out = []
        for row in rows:
            if row.component not in self.parts or row.component not in self.matrices:
                raise _bad(f"{field}.component", f"{row.component!r} 不是自制零件组件")
            holes = self.parts[row.component].holes
            found = next((h for h in holes if h.name == row.feature), None)
            if found is None:
                raise _bad(f"{field}.feature", f"{row.component} 没有孔特征 {row.feature!r}，"
                           f"可用 {sorted(h.name for h in holes)}")
            m = self.matrices[row.component]
            for hole in found.instances:
                entry, axis = apply(m, hole.xyz), _rotate(m, hole.normal)
                if abs(abs(sum(a * b for a, b in zip(axis, normal))) - 1) > 1e-6:
                    raise _bad(f"{field}.feature", f"{row.feature} 的轴线不垂直于接口面")
                depth = sum((e - o) * n for e, o, n in zip(entry, origin, normal))
                if abs(depth) > 1e-6 and not found.through:
                    raise _bad(f"{field}.feature", f"{row.feature} 是盲孔且不开在接口面上")
                out.append(dict(axis_origin=_clean(e - depth * n for e, n in zip(entry, normal)),
                                screw=row.screw, kind=found.type))
        return out

    def _solid_box(self, component: str) -> bool:
        p = self.parts.get(component)
        if p is None:
            return False
        spec = self.specs.get(p.name)
        return bool(spec is not None and p.base_type == "extrude" and p.profile and p.profile.shape == "rect"
                    and not p.profile.data.get("corner_radius") and not spec.features
                    and not (p.holes or p.pockets or p.bosses or p.finishes))

    def carried(self, motions: Sequence[MotionSpec]) -> dict[str, str]:
        """装在运动基准（from 或 to）上的组件及其下游组件 → 运动名。"""
        out: dict[str, str] = {}
        changed = True
        while changed:
            changed = False
            for c in self.components.values():
                if c.place is None or c.id in out:
                    continue
                target = c.place.to.partition(".")[0]
                hit = next((m.name for m in motions if c.place.to in (m.start, m.to)), out.get(target))
                if hit:
                    out[c.id], changed = hit, True
        return out

    def motion(self, spec: MotionSpec, index: int) -> dict[str, Any]:
        field = f"motions[{index}]"
        if spec.kind == "rotary":
            angle = _finite(spec.angle_deg, f"{field}.angle_deg")
            if not 1e-6 < abs(angle) <= 360:
                raise _bad(f"{field}.angle_deg", f"回转角须非零且绝对值不超过 360，收到 {angle:g}")
            frame = self.frame(spec.start, None, f"{field}.from")
            return dict(kind="rotary", axis=_clean(frame[i][2] for i in range(3)),
                        center=_clean(frame[i][3] for i in range(3)), angle_deg=angle,
                        states=dict(spec.states), default=spec.default, section_mm=None, tip_mm=None,
                        **({"rides_on": spec.rides_on} if spec.rides_on else {}))
        serial = {"rides_on": spec.rides_on} if spec.rides_on else {}
        start, end = self.origin(spec.start, f"{field}.from"), self.origin(spec.to, f"{field}.to")
        travel = math.dist(start, end)
        if travel < 1e-6:
            raise _bad(f"{field}.to", "与 from 基准重合，行程为 0")
        section = tip = None
        if spec.section_mm is not None:
            section = _positive(spec.section_mm, f"{field}.section_mm")
            tip = _positive(spec.tip_mm, f"{field}.tip_mm")
        elif spec.start.partition(".")[0] in self.lib:
            raise _bad(f"{field}.section_mm", "库件只有一个外形框，须给 section_mm 和 tip_mm 描述杆的包络")
        return dict(axis=_clean((b - a) / travel for a, b in zip(start, end)), travel_mm=round(travel, _DECIMALS),
                    states=dict(spec.states), default=spec.default, section_mm=section, tip_mm=tip, **serial)

    def leaves(self, motions: Sequence[MotionSpec], rows: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
        carried = self.carried(motions)
        boxes: dict[str, list[float]] = {}
        for _, component, _ in self.instances:
            b = (self.parts.get(component) or self.lib[component]).bbox
            boxes[component] = [b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax]
        rods = []
        for index, spec in enumerate(motions):
            row = rows[spec.name]
            if row["section_mm"] is None:
                continue
            field = f"motions[{index}]"
            component, m, datum = self.datum(spec.start, f"{field}.from")
            local = [sum(m[k][i] * row["axis"][k] for k in range(3)) for i in range(3)]  # R^T · axis
            k = max(range(3), key=lambda i: abs(local[i]))
            if abs(abs(local[k]) - 1) > 1e-6:
                raise _bad(f"{field}.to", "运动方向不是组件的主轴方向，无法描述杆的包络")
            sign = math.copysign(1.0, local[k])
            root = sign * datum.origin[k]  # 沿运动方向的坐标 s
            tip = root + row["tip_mm"]
            front = root
            if component in self.lib:
                part, box = self.lib[component], boxes[component]
                if tip < max(sign * box[2 * k], sign * box[2 * k + 1]) - 1e-6:
                    raise _bad(f"{field}.tip_mm", "杆尖没有到达库件外形框的末端，包络会漏掉一段")
                frame = (self.library.items[part.code].get("mount") or {}).get("frame")
                if frame:  # 缸体框截到前端（安装面与前端凸台最远处），之外只有活塞杆
                    points = [part.references[frame].origin, *(f[p] for f in part.fits for p in ("p0", "p1"))]
                    front = max(sign * p[k] for p in points)
                    if sign > 0:
                        box[2 * k + 1] = min(box[2 * k + 1], front)
                    else:
                        box[2 * k] = max(box[2 * k], -front)
            back = front - row["travel_mm"]
            if tip <= back:
                raise _bad(f"{field}.tip_mm", "杆尖在缸体内部")
            rod = []
            for i in range(3):
                if i == k:
                    rod += sorted((sign * back, sign * tip))
                else:
                    rod += [datum.origin[i] - row["section_mm"] / 2, datum.origin[i] + row["section_mm"] / 2]
            rods.append(dict(path=f"{component}#{spec.name}", bbox=_clean(rod),
                             matrix=[_clean(r) for r in m], solid_is_box=False, moves_with=spec.name))
        out = [dict(path=iid, bbox=_clean(boxes[component]), matrix=[_clean(r) for r in m],
                    solid_is_box=self._solid_box(component), moves_with=carried.get(component))
               for iid, component, m in self.instances]
        return out + rods

    def hardware(self, rows: Sequence[HardwareSpec], motions: Sequence[MotionSpec]) -> list[dict[str, Any]]:
        """螺钉头、螺母的包络：孔的实际位置沿外法向伸出一个头高，组件坐标。"""
        carried, out = self.carried(motions), []
        for index, row in enumerate(rows):
            field = f"hardware[{index}]"
            if row.component not in self.parts or row.component not in self.matrices:
                raise _bad(f"{field}.component", f"{row.component!r} 不是自制零件组件")
            found = next((h for h in self.parts[row.component].holes if h.name == row.feature), None)
            if found is None:
                raise _bad(f"{field}.feature", f"{row.component} 没有孔特征 {row.feature!r}")
            box = self.library.get(row.code).bbox
            half, height = max(box.xmax, -box.xmin, box.ymax, -box.ymin), box.zmax
            for i, hole in enumerate(found.instances, 1):
                k = max(range(3), key=lambda a: abs(hole.normal[a]))
                normal = hole.normal[k]
                if row.seat == "exit":
                    if not found.through:
                        raise _bad(f"{field}.seat", f"{row.feature} 不是通孔")
                    normal = -normal
                    base = hole.xyz[k] + normal * found.depth
                else:
                    base = hole.xyz[k] - normal * (found.cbore[1] if found.cbore else 0.0)
                bbox = []
                for a in range(3):
                    bbox += (sorted((base, base + normal * height)) if a == k
                             else [hole.xyz[a] - half, hole.xyz[a] + half])
                out.append(dict(path=f"{row.component}/{row.feature}[{i}]", bbox=_clean(bbox),
                                matrix=[_clean(r) for r in self.matrices[row.component]], solid_is_box=False,
                                moves_with=carried.get(row.component)))
        return out


def assembly_geometry(library: Library, parts: Sequence[Mapping[str, Any]], assembly: Mapping[str, Any] | None,
                      ports: Sequence[PortSpec | Mapping[str, Any]] = (),
                      motions: Sequence[MotionSpec | Mapping[str, Any]] = (),
                      action_points: Sequence[ActionPointSpec | Mapping[str, Any]] = (),
                      hardware: Sequence[HardwareSpec | Mapping[str, Any]] = ()) -> dict[str, Any]:
    """由零件规格、装配规格和接口/运动/作用点声明算出总装几何（模板和 custom 实例共用）。

    返回 {frames, leaves, motions, action_points}，约定见本模块开头。声明或引用不成立时抛 SPEC_INVALID。
    没有装配时返回空（有任何声明则报错）。占位变量须已替换。
    """
    ports = [_validated(PortSpec, p, f"ports[{i}]") for i, p in enumerate(ports)]
    motions = [_validated(MotionSpec, m, f"motions[{i}]") for i, m in enumerate(motions)]
    action_points = [_validated(ActionPointSpec, a, f"action_points[{i}]") for i, a in enumerate(action_points)]
    if assembly is None:
        if ports or motions or action_points:
            raise _bad("assembly", "声明了接口、运动或作用点但没有装配")
        return dict(frames={}, leaves=[], motions={}, action_points={})
    hardware = [_validated(HardwareSpec, h, f"hardware[{i}]") for i, h in enumerate(hardware)]
    reject_examples(library, _library_refs(parts, assembly))
    specs, resolved = {}, {}
    for raw in parts:
        spec = _validated(PartSpec, raw, "parts")
        specs[spec.name], resolved[spec.name] = spec, resolve_part(spec)
    built = _Assembled(library, resolved, _validated(AssemblySpec, assembly, "assembly"), specs)
    motion_rows, ends = {}, {}
    for i, spec in enumerate(motions):
        if spec.name in motion_rows:
            raise _bad(f"motions[{i}].name", f"运动名 {spec.name} 重复")
        motion_rows[spec.name] = built.motion(spec, i)
        ends[spec.name] = spec.to  # 回转运动没有终点基准
    carried = built.carried(motions)
    for i, spec in enumerate(motions):
        try:
            motion_chain(motion_rows, spec.name)
        except ValueError as exc:
            raise _bad(f"motions[{i}].rides_on", str(exc)) from None
        base = spec.start.partition(".")[0]
        if carried.get(base) != spec.rides_on:  # 骑在别的运动上的运动，其基准组件必须正好随那个运动移动
            raise _bad(f"motions[{i}].rides_on",
                       f"{base} 随运动 {carried[base]} 移动，须写 rides_on: {carried[base]}" if base in carried
                       else f"{base} 不随运动 {spec.rides_on} 移动，须把它装在该运动的基准上")

    def moving(row, field) -> None:
        component = row.ref.partition(".")[0]
        if row.moves_with is None:
            if component in carried:
                raise _bad(f"{field}.moves_with", f"{component} 随运动 {carried[component]} 移动，须写明")
        elif row.moves_with not in motion_rows:
            raise _bad(f"{field}.moves_with", f"没有运动 {row.moves_with!r}")
        elif row.ref in {ends[n] for n in motion_chain(motion_rows, row.moves_with)}:
            raise _bad(f"{field}.ref", "随运动移动的对象须引用比例 0 处的基准，不能引用运动终点")

    frames, points = {}, {}
    for i, port in enumerate(ports):
        field = f"ports[{i}]"
        if port.name in frames:
            raise _bad(f"{field}.name", f"接口名 {port.name} 重复")
        matrix = built.frame(port.ref, port.normal, f"{field}.ref")
        moving(port, field)
        datum = built.datum(port.ref, f"{field}.ref")[2]
        if isinstance(port.holes, str):
            raise _bad(f"{field}.holes", "占位变量没有替换成孔引用列表")
        holes = [] if port.holes is None else port.holes if isinstance(port.holes, list) else [port.holes]
        surface = None if port.surface_mm is None else [
            _positive(v, f"{field}.surface_mm[{k}]") for k, v in enumerate(port.surface_mm)]
        frames[port.name] = dict(
            matrix=matrix, dof=port.dof or ("planar" if datum.kind == "plane" else "fixed"),
            capacity=port.capacity or "one", moves_with=port.moves_with, surface_mm=surface,
            holes=built.holes(holes, matrix, f"{field}.holes"))
        if port.thread:
            frames[port.name]["thread"] = port.thread
    for i, row in enumerate(action_points):
        field = f"action_points[{i}]"
        if row.name in points:
            raise _bad(f"{field}.name", f"作用点名 {row.name} 重复")
        matrix = built.frame(row.ref, row.normal, f"{field}.ref")
        moving(row, field)
        points[row.name] = dict(matrix=matrix, moves_with=row.moves_with, function=row.function)
    return dict(frames=frames, motions=motion_rows,
                leaves=built.leaves(motions, motion_rows) + built.hardware(hardware, motions),
                action_points=points)


# ---------------- 目录 ----------------
@dataclass(frozen=True)
class ModuleRoot:
    path: Path
    trusted: bool = False  # 只有受信目录里的 sizing.py 会被执行


PACKAGE_ROOT = ModuleRoot(Path(__file__).resolve().parents[1] / "data" / "modules", trusted=True)
_configured: tuple[ModuleRoot, ...] = ()


def configure_roots(extra: Sequence[ModuleRoot] = ()) -> None:
    """在包内模板之外追加模板目录（项目包等）。传空序列即恢复默认。"""
    global _configured
    _configured = tuple(extra)


@dataclass(frozen=True)
class Module:
    spec: ModuleSpec
    path: Path
    trusted: bool


def _yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise CadError(SPEC_INVALID, f"cannot read {path}: {exc}") from None


def _file(module: Path, name: str) -> Path:
    path = (module / name).resolve()
    if path.parent != module.resolve() or not path.is_file():
        raise CadError(SPEC_INVALID, f"{module.name}: {name!r} must be a file inside the module directory")
    return path


def _modules(roots: Sequence[ModuleRoot] | None) -> dict[str, Module]:
    found: dict[str, Module] = {}
    if roots is None:
        # 项目包是已安装的代码，其模板目录里的 sizing.py 受信。
        roots = (PACKAGE_ROOT, *_configured,
                 *(ModuleRoot(p.modules, trusted=True) for p in mounted() if p.modules is not None))
    for root in roots:
        for directory in sorted(p for p in root.path.glob("*") if (p / "module.yaml").is_file()):
            try:
                spec = ModuleSpec.model_validate(_yaml(directory / "module.yaml"))
            except ValidationError as exc:
                raise CadError(SPEC_INVALID, f"{directory}/module.yaml: {exc}") from None
            if spec.entry.id != f"module/{directory.name}":
                raise CadError(SPEC_INVALID, f"{directory}: entry.id must be module/{directory.name}")
            if spec.entry.id in found:
                raise CadError(SPEC_INVALID, f"duplicate module {spec.entry.id}")
            found[spec.entry.id] = Module(spec, directory, root.trusted)
    return found


def _get(module_id: str, roots: Sequence[ModuleRoot] | None) -> Module:
    key = module_id if "/" in module_id else f"module/{module_id}"
    modules = _modules(roots)
    if key not in modules:
        raise CadError(DOC_NOT_FOUND, f"unknown module {module_id!r}", hint=f"可用：{sorted(modules)}")
    return modules[key]


def entries(roots: Sequence[ModuleRoot] | None = None) -> list[Entry]:
    return [m.spec.entry for _, m in sorted(_modules(roots).items())]


def input_schema(spec: ModuleSpec) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "properties": {i.name: i.schema() for i in spec.inputs},
            "required": [i.name for i in spec.inputs if i.required]}


def read(entry_id: str, roots: Sequence[ModuleRoot] | None = None) -> dict[str, Any]:
    spec = _get(entry_id, roots).spec
    data = spec.model_dump(mode="json", exclude={"specs"}, by_alias=True)
    return {**data, "input_schema": input_schema(spec)}


# ---------------- 适用判定 ----------------
def _applicability(entry: Entry, facts: Mapping[str, Any]) -> dict[str, Any]:
    rows = []
    for kind, expressions in (("applies_when", entry.applies_when), ("excludes_when", entry.excludes_when)):
        for expr in expressions:
            value = evaluate_condition(expr, facts)
            wanted = kind == "applies_when"
            result = "未知" if value is None else "满足" if value is wanted else "不满足"
            rows.append(dict(kind=kind, expr=expr, value=value, result=result))
    results = {r["result"] for r in rows}
    status = "not_applicable" if "不满足" in results else "unknown" if "未知" in results else "applicable"
    return dict(module=entry.id, status=status, conditions=rows)


def applicability(module_id: str, facts: Mapping[str, Any],
                  roots: Sequence[ModuleRoot] | None = None) -> dict[str, Any]:
    return _applicability(_get(module_id, roots).spec.entry, facts)


# ---------------- 展开 ----------------
def _sizing(module: Module, name: str):
    if not module.trusted:
        raise CadError(SPEC_INVALID, f"{module.spec.entry.id}: sizing.py 只从受信目录加载")
    path = _file(module.path, "sizing.py")
    key = "cadmcp_sizing_" + hashlib.sha256(str(path).encode()).hexdigest()[:16]
    spec = importlib.util.spec_from_file_location(key, path)
    code = importlib.util.module_from_spec(spec)
    # 直接编译源码执行，不写也不读 __pycache__
    exec(compile(path.read_bytes(), str(path), "exec"), code.__dict__)
    if not callable(getattr(code, name, None)):
        raise CadError(SPEC_INVALID, f"{path} has no function {name!r}")
    return getattr(code, name)


def _numbers(env: Mapping[str, Any]) -> dict[str, float]:
    return {k: v for k, v in env.items() if type(v) in (int, float)}


def _value(expression: float | str, env: Mapping[str, Any]) -> Any:
    """变量名原样取值（可为字符串），'文字' 是字面量，其余按算术表达式计算。"""
    if isinstance(expression, str):
        if expression in env:
            return env[expression]
        if len(expression) > 1 and expression[0] == expression[-1] == "'":
            return expression[1:-1]
    return evaluate(expression, _numbers(env))


def _text(value: Any) -> str:
    return f"{value:.10g}" if isinstance(value, float) else str(value)


def _fill(node: Any, env: Mapping[str, Any]) -> Any:
    if isinstance(node, dict):
        return {k: _fill(v, env) for k, v in node.items()}
    if isinstance(node, list):
        out = []
        for v in node:  # 列表里整项是占位变量且取值为列表时，就地展开
            filled = _fill(v, env)
            splice = isinstance(v, str) and _PLACEHOLDER.fullmatch(v) and isinstance(filled, list)
            out += filled if splice else [filled]
        return out
    if not isinstance(node, str):
        return node

    def lookup(match):
        if match[1] not in env:
            raise CadError(SPEC_INVALID, f"template variable ${{{match[1]}}} is not defined")
        return env[match[1]]

    if whole := _PLACEHOLDER.fullmatch(node):
        value = lookup(whole)
        # 整数值保持整数写法，规格和图号里不出现 130.0
        return int(value) if isinstance(value, float) and value.is_integer() else value
    return _PLACEHOLDER.sub(lambda m: _text(lookup(m)), node)


def _inputs(spec: ModuleSpec, inputs: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    errors, env, assumptions = [], {}, []
    if unknown := set(inputs) - {i.name for i in spec.inputs}:
        errors.append(f"未知输入 {sorted(map(str, unknown))}")
    for item in spec.inputs:
        if item.name not in inputs:
            if item.optional:
                continue
            if item.required:
                errors.append(f"缺少输入 {item.name}（{item.description}）")
                continue
            assumptions.append(f"未给 {item.name}，采用默认值 {_text(item.default)}{item.unit}：{item.description}")
        try:
            env[item.name] = item.check(inputs.get(item.name, item.default))
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        raise CadError(SPEC_INVALID, "；".join(errors), details={"reasons": errors})
    return env, assumptions


def _validated(model: type, raw: Any, where: str) -> Any:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise CadError(SPEC_INVALID, f"{where}: {exc}") from None


def expand(module_id: str, inputs: Mapping[str, Any], *, prefix: str, library: Library | None = None,
           roots: Sequence[ModuleRoot] | None = None) -> dict[str, Any]:
    """按输入展开模板。任何一步不成立都抛 CadError（details.reasons 给原因），不返回半成品。"""
    try:
        return _expand(module_id, inputs, prefix, library, roots)
    except CadError as exc:
        if exc.details is None:
            exc.details = {"reasons": [exc.message]}
        raise


def _expand(module_id, inputs, prefix, library, roots) -> dict[str, Any]:
    module = _get(module_id, roots)
    spec, library = module.spec, library or Library.default()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,23}", prefix):
        raise CadError(SPEC_INVALID, "prefix 须以字母开头，只含字母、数字、下划线，最长 24")
    env, assumptions = _inputs(spec, inputs)
    verdict = _applicability(spec.entry, env)
    if blocked := [r for r in verdict["conditions"] if r["result"] != "满足"]:
        raise _stop("超出适用范围：" + "；".join(
            f"{r['kind']} {r['expr']!r} {r['result']}" for r in blocked), conditions=verdict["conditions"])
    given = dict(env)
    env["prefix"] = prefix

    selected: dict[str, dict[str, Any]] = {}
    derived: dict[str, float] = {}
    # select 和 derived 按依赖关系求值：变量齐了的先算
    pending: list[SelectSpec | DerivedSpec] = [*spec.select, *spec.derived]
    produced = {s.name + "_" for s in spec.select}

    def needs(item) -> set[str]:
        texts = [item.expr] if isinstance(item, DerivedSpec) else [a for a in item.args.values() if isinstance(a, str)]
        return {n for t in texts if not t.startswith("'") for n in re.findall(r"\b[A-Za-z][A-Za-z0-9_]*\b", t)
                if n not in env and (any(n.startswith(p) for p in produced) or any(n == d.name for d in spec.derived))}

    while pending:
        item = next((i for i in pending if not needs(i)), None)
        if item is None:
            raise CadError(SPEC_INVALID, f"{spec.entry.id}: 无法求值，循环依赖或引用了不存在的结果："
                           f"{sorted(set().union(*map(needs, pending)))}")
        pending.remove(item)
        if isinstance(item, DerivedSpec):
            env[item.name] = derived[item.name] = evaluate(item.expr, _numbers(env))
            continue
        kind, _, name = item.func.partition(":")
        function = _sizing(module, name) if kind == "sizing" and name else FUNCTIONS.get(item.func)
        if function is None:
            raise CadError(SPEC_INVALID, f"unknown function {item.func!r}", hint=f"可用：{sorted(FUNCTIONS)}")
        if item.when is not None and not set(item.when) & set(inputs):
            env.update({f"{item.name}_{k}": v for k, v in item.otherwise.items()})
            continue
        absent = {i.name for i in spec.inputs if i.optional and i.name not in env}
        args = {k: _value(v, env) for k, v in item.args.items() if not (isinstance(v, str) and v in absent)}
        try:
            result = dict(function(library, **args))
        except (TypeError, KeyError) as exc:
            raise CadError(SPEC_INVALID, f"{spec.entry.id} select {item.name}: {item.func} 调用失败 {exc!r}") from None
        assumptions += result.pop("assumptions", [])
        reject_examples(library, [v for v in result.values() if isinstance(v, str) and v in library.items])
        selected[item.name] = result
        values = {f"{item.name}_{k}": v for k, v in result.items()}
        if clash := set(values) & (set(env) | {d.name for d in spec.derived}):
            raise CadError(SPEC_INVALID, f"{spec.entry.id}: select {item.name} 结果与已有变量重名 {sorted(clash)}")
        env.update(values)

    checks = []
    for check in spec.checks:
        actual, limit = evaluate(check.left, _numbers(env)), evaluate(check.right, _numbers(env))
        margin = actual - limit if check.op == ">=" else limit - actual
        checks.append(dict(name=check.name, actual=round(actual, 6), op=check.op, limit=round(limit, 6),
                           margin=round(margin, 6), unit=check.unit, passed=margin >= -1e-9))
    if failed := [c for c in checks if not c["passed"]]:
        reasons = [f"{c['name']}：{c['actual']:g} 应 {c['op']} {c['limit']:g} {c['unit']}，差 {-c['margin']:g}"
                   for c in failed]
        raise CadError(CHECKS_NOT_PASSED, "校核不通过：" + "；".join(reasons),
                       details={"reasons": reasons, "checks": checks})

    def load(name: str) -> Any:
        return _fill(_yaml(_file(module.path, name)), env)

    parts, names = [], set()
    for file in spec.specs.parts:
        raw = load(file)
        reject_examples(library, _library_refs([raw], {}))
        part = _validated(PartSpec, raw, file)
        resolve_part(part)  # 几何不成立时在这里停下，而不是等到 CAD
        parts.append(raw)
        names.add(part.name)
    assembly = load(spec.specs.assembly)
    reject_examples(library, _library_refs([], assembly))
    model = _validated(AssemblySpec, assembly, spec.specs.assembly)
    for component in model.components:
        kind, _, ref = component.source.partition(":")
        if kind == "part" and ref not in names:
            raise CadError(SPEC_INVALID, f"{spec.specs.assembly}: {component.id} 引用了模板外的零件 {ref}")
        if kind == "lib":
            library.get(ref)
    for extra in model.bom_extras:
        library.get(extra.source.removeprefix("lib:"))
    drawings = []
    for file in spec.specs.drawings:
        raw = load(file)
        drawing = _validated(DrawingSpec, raw, file)
        if drawing.model not in names | {model.name}:
            raise CadError(SPEC_INVALID, f"{file}: 图纸对象 {drawing.model} 不在本模板内")
        raw["title_block"] = {**raw.get("title_block", {}), "designer": "AI"}
        drawings.append(raw)

    ports = [_validated(PortSpec, _fill(p.model_dump(), env), f"ports[{i}]") for i, p in enumerate(spec.ports)]
    motions = [_validated(MotionSpec, _fill(m.model_dump(by_alias=True, exclude_none=True), env), f"motions[{i}]")
               for i, m in enumerate(spec.motions)]
    hardware = [_validated(HardwareSpec, _fill(h.model_dump(), env), f"hardware[{i}]")
                for i, h in enumerate(spec.hardware)]
    geometry = assembly_geometry(library, parts, assembly, ports, motions, spec.action_points, hardware)
    adjust = [a.model_dump() for a in spec.adjust]

    assumptions += _fill(spec.assumptions, env)
    out = dict(parts=parts, assembly=assembly, drawings=drawings, derived=derived, selected=selected,
               checks=checks, assumptions=assumptions)
    extra = {**geometry, **({"adjust": adjust} if adjust else {})}
    rows = [p.model_dump() for p in ports]
    # 只有用到总装字段的模板才把它们纳入摘要，旧模板的摘要与原来一致。
    declared = spec.motions or spec.action_points or spec.adjust or any(
        set(r) - {"name", "kind", "ref", "description"} for r in rows)
    hashed = {**out, **({**extra, "ports": rows} if declared else {})}
    return {**out, **extra, "ports": rows, "acceptance": _fill(spec.acceptance, env),
            "digest": digest(dict(module=spec.entry.id, prefix=prefix, inputs=given, **hashed))}

"""设计项目的对象。全部严格校验，审批字段不在任何可提交的模型里。"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_serializer, model_validator

from ..ir.common import Strict
from ..registry.modules import ActionPointSpec, MotionSpec, PortSpec

Id = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")]
InstanceId = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,23}$")]  # 同时用作展开前缀
Text = Annotated[str, Field(min_length=1, max_length=2000)]
Anchor = Annotated[str, Field(pattern=r"^F\d+#.+$", description="<输入文件号>#<文件内锚点>")]
Origin = Literal["client", "calculated", "assumed"]
Number = Annotated[StrictFloat, Field(allow_inf_nan=False)]


class _Sourced(Strict):
    origin: Origin = Field(description="client=客户给定（须有锚点）、calculated=计算得出、assumed=假定")
    anchor: Anchor | None = None
    basis: Text = Field(description="依据：原文摘录、计算过程或假定理由")

    @model_validator(mode="after")
    def _client_has_anchor(self):
        if self.origin == "client" and not self.anchor:
            raise ValueError("origin=client 必须给 anchor")
        return self


class Quantity(_Sourced):
    value: Number
    unit: str = ""


Scalar = StrictBool | StrictInt | Number | StrictStr
# 数组输入（如底板的孔组）：每项是只含标量的对象，字段和取值由模板的 item_fields 校验
Rows = Annotated[list[dict[str, Scalar]], Field(min_length=1, max_length=64)]


class InputValue(_Sourced):
    value: Scalar | Rows


# ---------------- requirements ----------------
class Process(Strict):
    id: Id
    action: Text
    after: list[Id] = Field(default_factory=list, max_length=128, description="前置工序")
    input_state: Text
    output_state: Text
    functions: list[Id] = Field(min_length=1, max_length=32, description="所需机械功能，如 push、clamp、support")
    quantities: dict[str, Quantity] = Field(default_factory=dict, description="工艺力、行程等可选量")
    anchors: list[Anchor] = Field(min_length=1, max_length=32)


class Constraint(Strict):
    id: Id
    description: Text
    anchor: Anchor | None = None


class Acceptance(Strict):
    id: Id
    criterion: Text
    processes: list[Id] = Field(default_factory=list)
    anchor: Anchor | None = None
    limit: Quantity | None = Field(None, description="数值判据（可选），与 op 同给：承担机构的能力须满足 能力 op limit")
    op: Literal[">=", "<="] | None = None

    @model_validator(mode="after")
    def _limit_has_op(self):
        if (self.limit is None) != (self.op is None):
            raise ValueError("limit 与 op 必须同时给出")
        return self


class OpenItem(Strict):
    id: Id
    question: Text
    affects: list[Id] = Field(min_length=1, description="受影响的工序，解决前这些工序不能进入审批")


class Requirements(Strict):
    processes: list[Process] = Field(min_length=1, max_length=128)
    takt: Quantity | None = Field(None, description="节拍，单位 s")
    datums: list[Constraint] = Field(default_factory=list, max_length=64)
    keepouts: list[Constraint] = Field(default_factory=list, max_length=64)
    acceptance: list[Acceptance] = Field(default_factory=list, max_length=128)
    open_items: list[OpenItem] = Field(default_factory=list, max_length=128)


# ---------------- stations ----------------
class Parallel(Strict):
    after: list[Id] = Field(max_length=64, description="本工位内须先做完的工序（须排在本工序之前）；空=工位开始即可动作。"
                            "需求里的前置关系和同一运动机构的占用会自动串行，不用重复写")
    basis: Text = Field(description="可以与其他动作同时进行的依据")


class StationProcess(Strict):
    id: Id = Field(description="工序 id")
    time: Quantity = Field(description="该工序时间，单位 s")
    parallel: Parallel | None = Field(None, description="声明并行；不给=等排在前面的工序全部做完（串行）")


class Station(Strict):
    id: Id
    processes: list[StationProcess] = Field(min_length=1, max_length=64, description="按工位内执行顺序")


class Stations(Strict):
    stations: list[Station] = Field(min_length=1, max_length=64, description="按工件流向排序")
    transfer: Quantity | None = Field(None, description="每节拍内工件转运/上下料时间（与工位动作串行），单位 s；确实没有就填 0 并写依据")
    buffer: Quantity | None = Field(None, description="每节拍内缓冲/到位稳定等附加时间，单位 s；确实没有就填 0 并写依据")


# ---------------- concept ----------------
class Cover(Strict):
    """声明本机构的哪项能力承担哪个工艺量或验收判据；平台只核对声明，不按名字猜。"""
    quantity: str | None = Field(None, description="本工序 quantities 里的名字")
    acceptance: Id | None = Field(None, description="需求里的验收项 id")
    capability: str = Field(pattern=r"^(input|derived|selected|check)\..+$", description=(
        "input.<模板输入名> / derived.<推导量名> / selected.<选型名>.<字段> / check.<校核项名>（取实际值）；须带单位"))

    @model_validator(mode="after")
    def _one_target(self):
        if (self.quantity is None) == (self.acceptance is None):
            raise ValueError("quantity 与 acceptance 二选一")
        return self


class Serve(Strict):
    process: Id
    function: Id
    covers: list[Cover] = Field(default_factory=list, max_length=32, description="本工序的哪些量、哪些验收项由本机构的什么能力承担")


class Candidate(Strict):
    name: Text = Field(description="比较过的其他机构或模板")
    rejected_because: Text


# ---------------- custom 机构的计算 ----------------
class CalcValue(_Sourced):
    """计算输入或许用值：带来源的数值或字符串（如螺栓规格）。"""
    value: Number | StrictStr
    unit: str = ""


class Bind(Strict):
    """几何量取自本机构规格：零件里的尺寸（part + path），或某个运动的行程（motion）。"""
    part: str | None = Field(None, description="custom.parts 里的零件名")
    path: str | None = Field(None, description="base.* / features.<名>.* / parameters.<名> / bbox.x|y|z / thickness")
    motion: str | None = Field(None, description="custom.motions 里的运动名，取行程 mm")

    @model_validator(mode="after")
    def _one_source(self):
        if (self.part is None) != (self.path is None) or (self.part is None) == (self.motion is None):
            raise ValueError("绑定须给 part + path，或单给 motion")
        return self


class Criterion(Strict):
    result: str = Field(description="计算结果字段名，如 stress_MPa、deflection_mm")
    op: Literal[">=", "<="]
    limit: CalcValue | None = Field(None, description="许用值（带单位和来源）")
    safety_factor: CalcValue | None = Field(None, description="仅应力结果：许用值取材料库内屈服强度 / 安全系数")

    @model_validator(mode="after")
    def _one_limit(self):
        if (self.limit is None) == (self.safety_factor is None):
            raise ValueError("limit 与 safety_factor 二选一")
        return self


class Calc(Strict):
    name: InstanceId
    kind: str = Field(description=(
        "beam_cantilever / beam_simple / plate_circular_clamped / plate_circular_simple / shaft_combined / "
        "pin_joint / column_buckling / guide_unit / gripper_grip / strap_clamp / cylinder / screw_drive / "
        "belt_drive / bolt"))
    inputs: dict[str, CalcValue | Bind] = Field(min_length=1, description="几何量尽量绑定模型，其余给带来源的值")
    criteria: list[Criterion] = Field(min_length=1, max_length=16)
    material: str | None = Field(None, description="取材料性能的零件名；缺省取绑定到的零件")
    share: CalcValue | None = Field(None, description=(
        "载荷分担数（≥1，无单位，带来源）：几处相同结构分担工艺载荷时，按 计算载荷×分担数 与工艺量比较"))

    @model_serializer(mode="wrap")
    def _sparse(self, handler):
        return {k: v for k, v in handler(self).items() if k != "share" or v is not None}


class Custom(Strict):
    note: Text = Field(description="说明为何不用模板。本机构未经模板校核")
    parts: list[dict] = Field(min_length=1, max_length=32, description="PartSpec")
    assembly: dict | None = Field(None, description="AssemblySpec")
    drawings: list[dict] = Field(default_factory=list, max_length=32, description="DrawingSpec")
    ports: list[PortSpec] = []
    motions: list[MotionSpec] = Field(default_factory=list, max_length=16, description="同模板 module.yaml 的 motions")
    action_points: list[ActionPointSpec] = Field(default_factory=list, max_length=32,
                                                 description="同模板 module.yaml 的 action_points")
    calcs: list[Calc] = Field(default_factory=list, max_length=32, description="受力、强度、行程校核，由程序执行")

    @model_validator(mode="after")
    def _literals(self):
        for m in self.motions:
            if any(isinstance(v, str) for v in (*m.states.values(), m.section_mm, m.tip_mm)):
                raise ValueError(f"motions.{m.name}: custom 里 states、section_mm、tip_mm 须是数值")
        if len({c.name for c in self.calcs}) != len(self.calcs):
            raise ValueError("calcs 名称重复")
        return self

    @model_serializer(mode="wrap")
    def _sparse(self, handler):
        # 没用到的新字段不输出；motions 按别名 from 输出，存盘后能原样读回。
        out = handler(self)
        out["motions"] = [m.model_dump(mode="json", by_alias=True, exclude_none=True) for m in self.motions]
        out["action_points"] = [a.model_dump(mode="json", exclude_none=True) for a in self.action_points]
        return {k: v for k, v in out.items() if k not in ("motions", "action_points", "calcs") or v}


class Instance(Strict):
    id: InstanceId
    template: str = Field(pattern=r"^(custom|module/[a-z0-9]+(-[a-z0-9]+)*)$")
    serves: list[Serve] = Field(min_length=1, max_length=64)
    inputs: dict[str, InputValue] = Field(default_factory=dict, description="模板输入，逐个给依据")
    reason: Text = Field(description="选择理由")
    candidates: list[Candidate] = Field(default_factory=list, max_length=16)
    references: list[str] = Field(default_factory=list, max_length=32, description="依据的能力库条目 id")
    custom: Custom | None = None

    @model_validator(mode="after")
    def _custom(self):
        if (self.template == "custom") != (self.custom is not None):
            raise ValueError("template=custom 与 custom 规格必须同时出现")
        if self.custom and self.inputs:
            raise ValueError("custom 实例没有模板输入，依据写在 reason 和规格里")
        return self


class Interface(Strict):
    a: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*\.[A-Za-z][A-Za-z0-9_]*$", description="<实例>.<接口名>")
    b: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*\.[A-Za-z][A-Za-z0-9_]*$")
    description: Text


class Concept(Strict):
    instances: list[Instance] = Field(min_length=1, max_length=64)
    interfaces: list[Interface] = Field(default_factory=list, max_length=256)


"""整机布置对象：接地、配对、产品基准与工位摆放、运动状态、目标点、禁区、进出料。

长度 mm、角度度。世界系记作 W。欧拉角约定与装配规格一致（绕固定轴 X、Y、Z，R = Rz·Ry·Rx）。
接口和产品基准坐标系：原点在基准，Z 为外法向。引用方案实例和接口的字段由
``posegraph.solve`` 对照 concept 核对，这里只核对布置对象内部的引用。
"""
from __future__ import annotations

import math
from typing import Annotated, Any

from pydantic import Field, model_validator

from ..ir.common import Strict
from .model import Id, InstanceId, Number, Text, _Sourced

MAX_STATES = 16
HOME = "home"

PortRef = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,23}\.[A-Za-z][A-Za-z0-9_]*$",
                               description="<实例>.<接口名>")]
Vec3 = Annotated[list[Number], Field(min_length=3, max_length=3)]
Vec2 = Annotated[list[Number], Field(min_length=2, max_length=2)]
Box6 = Annotated[list[Number], Field(min_length=6, max_length=6,
                                     description="[xmin,xmax,ymin,ymax,zmin,zmax]")]
Positive = Annotated[Number, Field(gt=0)]


def _nonzero(vector: list[float], name: str) -> None:
    if math.hypot(*vector) < 1e-9:
        raise ValueError(f"{name} 不能是零向量")


def _box(box: list[float], name: str) -> None:
    if any(box[i] >= box[i + 1] for i in (0, 2, 4)):
        raise ValueError(f"{name} 须为 [xmin,xmax,ymin,ymax,zmin,zmax] 且每轴 min<max")


def _unique(keys: list, what: str) -> None:
    if dup := sorted({str(k) for k in keys if keys.count(k) > 1}):
        raise ValueError(f"{what} 重复：{dup}")


class AssemblyInfo(Strict):
    name: Text
    part_no: Text
    title: Text


class Ground(_Sourced):
    """W 上的一个安装面（origin_mm、rotate_deg 给出其坐标系，Z 为外法向），port 贴在它上面。"""
    port: PortRef
    origin_mm: Vec3
    rotate_deg: Vec3


class Mate(_Sourced):
    """offset、gap、clock 都在 a 端接口坐标系里量。"""
    a: PortRef
    b: PortRef
    offset_mm: Vec2 | None = None
    gap_mm: Number = 0.0
    clock_deg: Number | None = None


class Absolute(_Sourced):
    """直接给实例装配原点在 W 中的位姿（例外项，需工程师确认）。"""
    instance: InstanceId
    origin_mm: Vec3
    rotate_deg: Vec3


def _ref(kinds: str, what: str) -> Any:
    return Field(None, pattern=rf"^({kinds})-[0-9a-f]{{10}}@[0-9a-f]{{8}}$", description=what)


class Datum(_Sourced):
    """引用产品的面、孔时由程序算出 origin_mm、normal、x_dir，填了的数值须与之相符；
    不引用时三项都要填，并在检查里列为“未与产品几何核对”。编号用 cad_project_get(part='inputs/F1/planes') 查。"""
    id: Id
    face: str | None = _ref("PL", "基准面编号：normal 取外法向；没有 hole 时原点取 origin_mm（须在面上）或面的形心")
    hole: str | None = _ref("HO", "定位孔编号：原点取轴线与 face 的交点；没有 face 时取孔口（两端开口须给 normal）")
    x_to: str | None = _ref("HO|PL|BO", "x_dir 由原点指向它，如第二个定位孔；须先引用 face 或 hole")
    origin_mm: Vec3 | None = None
    normal: Vec3 | None = None
    x_dir: Vec3 | None = None

    @property
    def referenced(self) -> bool:
        return bool(self.face or self.hole)

    @property
    def derived(self) -> bool:
        """位置完全由产品几何决定（只引用面又自填 origin_mm 时，面内位置仍是填写值）。"""
        return bool(self.hole or (self.face and self.origin_mm is None))

    @model_validator(mode="after")
    def _frame(self):
        if not self.referenced:
            if self.x_to:
                raise ValueError(f"{self.id}: x_to 须与 face 或 hole 同时给出")
            if missing := [k for k in ("origin_mm", "normal", "x_dir") if getattr(self, k) is None]:
                raise ValueError(f"{self.id}: 没有引用 face 或 hole 时必须给出 {missing}")
        for name in ("normal", "x_dir"):
            if getattr(self, name) is not None:
                _nonzero(getattr(self, name), f"{self.id}.{name}")
        if self.normal is None or self.x_dir is None or self.referenced:
            return self
        cos = sum(a * b for a, b in zip(self.normal, self.x_dir)) / math.hypot(*self.normal) / math.hypot(*self.x_dir)
        if abs(cos) > 1e-6:
            raise ValueError(f"{self.id}: x_dir 必须与 normal 垂直")
        return self


class Product(_Sourced):
    """坐标系即 STEP 坐标系；bbox 由接入层用输入事实填写或核对。"""
    id: Id
    file: str = Field(pattern=r"^F\d+$", description="输入文件号")
    bbox_mm: Box6 | None = None
    datums: list[Datum] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _check(self):
        if self.bbox_mm is not None:
            _box(self.bbox_mm, f"{self.id}.bbox_mm")
        _unique([d.id for d in self.datums], f"{self.id} 的基准 id")
        return self


class ProductPlacement(_Sourced):
    station: Id
    product: Id
    datum: Id
    on: PortRef
    offset_mm: Vec2 | None = None
    clock_deg: Number | None = None


class State(Strict):
    id: Id
    set: dict[InstanceId, str] = Field(default_factory=dict, max_length=64, description="实例 → 运动状态名")


class Target(_Sourced):
    id: Id
    action: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,23}\.[A-Za-z][A-Za-z0-9_]*$", description="<实例>.<作用点>")
    product: Id
    station: Id
    feature: str | None = _ref("PL|HO", "目标所在的产品面或孔：核对点和方向，没填的由程序取面的形心或孔口")
    point_mm: Vec3 | None = None
    direction: Vec3 | None = Field(None, description="目标处向外的法向；孔取孔口朝外方向")
    pin_d_mm: Positive | None = Field(None, description="作用点是插入该孔的定位销时的直径")
    tolerance_mm: Positive
    tolerance_deg: Positive = Field(1.0, description="作用方向与目标法向相对方向的允许偏角")
    state: Id

    @model_validator(mode="after")
    def _located(self):
        if self.feature is None and (self.point_mm is None or self.direction is None):
            raise ValueError(f"{self.id}: 没有引用 feature 时必须给出 point_mm 和 direction")
        if self.pin_d_mm is not None and not (self.feature or "").startswith("HO"):
            raise ValueError(f"{self.id}: pin_d_mm 只用于引用孔的目标")
        return self


class Keepout(_Sourced):
    id: Id
    frame: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,47}(@[A-Za-z][A-Za-z0-9_-]{0,47})?$",
                       description="W、<产品>@<工位> 或实例 id")
    box_mm: Box6
    states: list[Id] = Field(default_factory=list, max_length=MAX_STATES, description="空=全部状态")


class Access(_Sourced):
    station: Id
    product: Id
    direction: Vec3 = Field(description="世界轴单位向量，如 [0,0,1]、[-1,0,0]")
    travel_mm: Positive


class Flow(_Sourced):
    direction: Vec3


class Layout(Strict):
    assembly: AssemblyInfo
    ground: Ground
    mates: list[Mate] = Field(default_factory=list, max_length=256)
    absolute: list[Absolute] = Field(default_factory=list, max_length=64)
    products: list[Product] = Field(default_factory=list, max_length=32)
    placements: list[ProductPlacement] = Field(default_factory=list, max_length=128)
    states: list[State] = Field(default_factory=list, max_length=MAX_STATES)
    targets: list[Target] = Field(default_factory=list, max_length=256)
    keepouts: list[Keepout] = Field(default_factory=list, max_length=128)
    access: list[Access] = Field(default_factory=list, max_length=128)
    flow: Flow | None = None

    def state_ids(self) -> list[str]:
        return [s.id for s in self.states] or [HOME]

    @model_validator(mode="after")
    def _references(self):
        _unique([tuple(sorted((m.a, m.b))) for m in self.mates], "配对")
        _unique([a.instance for a in self.absolute], "absolute 实例")
        _unique([p.id for p in self.products], "产品 id")
        _unique([(p.product, p.station) for p in self.placements], "产品@工位")
        for name in ("states", "targets", "keepouts"):
            _unique([x.id for x in getattr(self, name)], f"{name} id")
        datums = {p.id: {d.id for d in p.datums} for p in self.products}
        for p in self.placements:
            if p.product not in datums:
                raise ValueError(f"placements: 产品 {p.product} 不存在")
            if p.datum not in datums[p.product]:
                raise ValueError(f"placements: {p.product} 没有基准 {p.datum}")
        placed = {(p.product, p.station) for p in self.placements}
        states = set(self.state_ids())
        for kind, rows in (("targets", self.targets), ("access", self.access)):
            for row in rows:
                if (row.product, row.station) not in placed:
                    raise ValueError(f"{kind}: {row.product}@{row.station} 没有 placement")
        for t in self.targets:
            if t.direction is not None:
                _nonzero(t.direction, f"{t.id}.direction")
            if t.state not in states:
                raise ValueError(f"targets: {t.id} 的状态 {t.state} 不存在")
        for k in self.keepouts:
            _box(k.box_mm, f"{k.id}.box_mm")
            if "@" in k.frame and tuple(k.frame.split("@")) not in placed:
                raise ValueError(f"keepouts: {k.id} 的坐标系 {k.frame} 没有 placement")
            if unknown := [s for s in k.states if s not in states]:
                raise ValueError(f"keepouts: {k.id} 的状态 {unknown} 不存在")
        for a in self.access:
            if sorted(map(abs, a.direction)) != [0, 0, 1]:
                raise ValueError(f"access: direction 须为世界轴单位向量，收到 {a.direction}")
        if self.flow:
            _nonzero(self.flow.direction, "flow.direction")
        return self

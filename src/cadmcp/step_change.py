"""A common part frame and explicit design changes in millimetres."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile
from .slot_layout import Length, Position


class ChangeCylinder(Strict):
    shape: Literal["cylinder"]
    axis: Literal["X", "Y", "Z"]
    center_mm: tuple[Position, Position] = Field(description="略去轴向坐标后按 XYZ 顺序排列的两坐标")
    diameter_mm: Length
    span_mm: tuple[Position, Position]

    @model_validator(mode="after")
    def ordered(self):
        if self.span_mm[1] <= self.span_mm[0]:
            raise ValueError("cylinder needs increasing axial limits")
        return self


class ChangeBox(Strict):
    shape: Literal["box"]
    lower_mm: tuple[Position, Position, Position]
    upper_mm: tuple[Position, Position, Position]

    @model_validator(mode="after")
    def ordered(self):
        if any(a >= b for a, b in zip(self.lower_mm, self.upper_mm, strict=True)):
            raise ValueError("box needs increasing limits on every axis")
        return self


class MaterialEdit(Strict):
    name: Label
    operation: Literal["add", "remove"]
    tool: Annotated[ChangeCylinder | ChangeBox, Field(discriminator="shape")]


class SpanResize(Strict):
    """Translate both ends independently within a verified constant section."""
    name: Label
    axis: Literal["X", "Y", "Z"]
    station_mm: Position = Field(description="本步操作前的等截面段中心坐标")
    low_shift_mm: Position = Field(description="小坐标一端的有符号轴向位移")
    high_shift_mm: Position = Field(description="大坐标一端的有符号轴向位移")
    guard_mm: Length = Field(ge=.001, description="实际切分区域两端额外核实的等截面长度")

    @model_validator(mode="after")
    def check(self):
        if abs(self.high_shift_mm-self.low_shift_mm) < .001:
            raise ValueError("span change must be at least 0.001 mm")
        return self


class StepChange(Strict):
    basis: Label
    original: RingFile
    resizes: list[SpanResize] = Field(default_factory=list, max_length=8,
        description="先按序调整直线等截面段的长度，端部整体平移。仅供新件几何试算。")
    edits: list[MaterialEdit] = Field(max_length=48,
        description="变长后按顺序重放增料或去料，两个列表都空才要求不变。增料通常意味着需新制。")

    @model_validator(mode="after")
    def names(self):
        steps = [*self.resizes, *self.edits]
        if len({op.name.casefold() for op in steps}) != len(steps):
            raise ValueError("duplicate edit name")
        return self


class NativeStepChange(StepChange):
    configuration: Label = Field(description="新建 SolidWorks 零件复开时预期的活动构型")

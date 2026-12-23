"""Size and compile a four-post support with a clear through passage along Y."""
from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .spacer import Nonnegative, Positive, SpacerOption, Text

Name = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,39}$")]


class SupportPlate(Strict):
    thickness_mm: Positive
    thickness_pm_mm: Positive
    hole_mm: Positive
    hole_pm_mm: Positive
    position_radius_mm: Nonnegative = Field(description="各孔轴线相对共同装配基准的径向偏差上限，含装配偏移")
    edge_loss_mm: Nonnegative = Field(description="各孔口及外边每侧最大退让量")

    @model_validator(mode="after")
    def positive_sizes(self):
        if self.hole_mm <= self.hole_pm_mm or self.thickness_mm <= self.thickness_pm_mm + 2 * self.edge_loss_mm:
            raise ValueError("plate requires a positive through bore and a straight wall")
        return self


class SupportRequest(Strict):
    """Matched parallel plates, one material. Each post has one full-height spacer."""
    project: Name
    number_prefix: Text
    revision: Text
    basis: Text
    material: Text
    density_kg_m3: Positive
    surface_treatment: Text
    bottom: SupportPlate
    top: SupportPlate
    target_mm: Positive
    target_pm_mm: Positive
    passage_width_mm: Positive
    passage_height_mm: Positive
    max_width_mm: Positive
    max_depth_mm: Positive
    min_pitch_y_mm: Positive
    fixed_pitch_mm: tuple[Positive, Positive] | None = None
    grid_mm: Positive = Field(description="自由孔距和外形向上取整的步长")
    outline_pm_mm: Positive = Field(description="以中心对称的整板宽、深尺寸单侧偏差")
    local_height_pm_mm: Nonnegative = Field(description="各站高度附加单侧偏差，含两板局部形位及通道内凸出量")
    max_spread_mm: Positive = Field(description="允许的最大站间高度差")
    max_diagonal_mm: Positive = Field(description="允许的四支点两对角高度和之差的绝对值")
    shaft_max_mm: Positive = Field(description="穿过三段孔的同一圆柱包络直径上限，轴线位于理论位置")
    post_offset_mm: Nonnegative = Field(description="隔套轴线相对理论孔位的径向偏差上限")
    min_clearance_mm: Nonnegative
    min_wall_mm: Positive
    min_support_mm2: Positive
    min_post_gap_mm: Positive
    min_edge_mm: Positive = Field(description="隔套外缘或孔口至板边有效平面的最小余量")
    tool_radius_mm: Positive = Field(description="理论孔轴处装拆所需径向包络，含余量")
    pair_cost_per_mm2: Positive = Field(description="两块指定厚度板合计的单位投影面积比较成本，与隔套同币种")
    options: list[SpacerOption] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_request(self):
        if self.target_mm <= self.bottom.thickness_mm + self.top.thickness_mm:
            raise ValueError("nominal height must exceed both plates together")
        if len({o.code.casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate option code")
        return self

"""Conservative edge-slot construction for an axially floating screw cap."""
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .port_order import FixedPart
from .ring_plate import RingFile
from .slot_layout import Allowance, Length


class AdjusterRelief(Strict):
    basis: Label
    board: RingFile = Field(description="背板零件系，靠头面 Z=0，板体在 +Z，开放端 Y=0，板体在 -Y")
    screw: FixedPart = Field(description="头下止推位置的内六角螺钉到背板的位姿，杆向 -Y，浮动向 +Y")
    float_mm: Allowance
    min_gap_mm: Length = Field(ge=.001)
    allowance_mm: Allowance = Field(description="尺寸、位置和加工偏差造成的空间距离损失上界")
    cutters_mm: list[Annotated[Length, Field(ge=.1, le=500)]] = Field(min_length=1, max_length=12)
    increment_mm: Length = Field(ge=.001, description="槽深与刀心行程向上圆整步长")
    min_floor_mm: Length = Field(ge=.01)
    min_web_mm: Length = Field(ge=.01, description="槽侧及封闭端的最小保留宽度")
    export_cutter_mm: Length | None = Field(default=None, description="仅导出指定刀径已验证的试切 STEP")

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.cutters_mm)) != len(self.cutters_mm):
            raise ValueError("duplicate cutter")
        if self.export_cutter_mm is not None and self.export_cutter_mm not in self.cutters_mm:
            raise ValueError("export cutter must be listed")
        return self

"""Axial stock beyond the last required full thread, excluding the drill point."""
from decimal import Decimal

from pydantic import Field, model_validator

from .ir.common import Strict
from .slot_layout import Allowance, Length, _d


class TapProcess(Strict):
    basis: str = Field(min_length=1, max_length=1024, description="刀具、加工方式及独立预留量的依据")
    lead_mm: Length = Field(description="最后完整牙至丝锥最前端的最大轴向长度")
    overtravel_mm: Allowance = Field(description="未计入牙深偏差的额外轴向超程上限")
    bottom_clearance_mm: Allowance = Field(description="刀尖至底孔直段终点的最低预留，含工艺要求的容屑空间")

    @model_validator(mode="after")
    def check(self):
        if not self.basis.strip():
            raise ValueError("tap process evidence required")
        return self

    def required(self, project_min=None) -> Decimal:
        total = _d(self.lead_mm) + _d(self.overtravel_mm) + _d(self.bottom_clearance_mm)
        return max(total, _d(project_min)) if project_min is not None else total

    def budget(self, available: Decimal, project_min=None) -> dict:
        required = self.required(project_min)
        return dict(**self.model_dump(), process_min_mm=float(self.required()), project_min_mm=project_min,
                    governing_min_mm=float(required), available_mm=float(available),
                    margin_mm=float(available-required), production_release=False)

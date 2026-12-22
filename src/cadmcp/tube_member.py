"""Inputs for a trial drawing of one locally aligned tube from STEP."""
from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile


class TubeMember(Strict):
    source: RingFile = Field(description="单一矩形管 STEP，截面中心在 XY 原点，轴向从 Z=0 到正端")
    basis: Label
    name: Label
    part_no: Label
    title: Label
    material: Label = Field(description="试件假设材料，须另核原始材料证明")
    overrun_mm: float = Field(gt=0, le=10, description="建模刀具越过近壁进入空腔的距离，不作为加工深度")

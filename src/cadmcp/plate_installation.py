"""Position a translating trial plate against stationary mounting faces."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .adjustable_plate import AdjustablePlate, design_adjustable_plate
from .assembly_change import Frame
from .drawing_delivery import Label
from .ir import PartSpec
from .ir.assembly_resolve import matmul, translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .ring_plate import RingFile, _Loss, _Size


def _right_handed(frame):
    x, y, z = [row[:3] for row in frame]
    if math.dist([x[k-2]*y[k-1]-x[k-1]*y[k-2] for k in range(3)], z) > 1e-8:
        raise ValueError("plate installation requires right-handed rigid frames")


class PlateMember(Strict):
    name: Label
    source: RingFile
    pose: Frame = Field(description="从该 STEP 到共同装配坐标的三行位姿，平移 mm")
    minimum_support_mm2: _Size | None = Field(None, description="指定时为接触座，省略时为禁止接触的障碍件")


class PlateGuide(Strict):
    seat: Label
    bore_diameter_mm: _Size = Field(description="座上实测配孔入口直径，攻丝用底孔径")
    straight_depth_mm: _Size = Field(description="要求从贴合平面起的完整圆柱壁深度")
    tool_radius_mm: _Size
    tool_reach_mm: _Size = Field(description="从板外侧向外直进直退需要的圆柱包络长度")


class PlateTrim(Strict):
    name: Label
    width_mm: _Size
    height_mm: _Size


class PlateInstallation(Strict):
    basis: Label
    plate: RingFile = Field(description="独立试板 STEP，必须与反算试件实体一致")
    face: Literal["top", "bottom"]
    frame: Frame = Field(description="板 XY 基准到共同装配坐标的位姿，局部 Z=0 取指定贴合面")
    members: list[PlateMember] = Field(min_length=1, max_length=24)
    guides: dict[Label, PlateGuide] = Field(description="每组固定杆各自的背座入口和工具包络")
    min_gap_mm: _Size
    tool_gap_mm: _Loss
    trims: list[PlateTrim] = Field(default_factory=list, max_length=8, description="按顺序试算经允许的同心缩板，不动孔系")
    budget: int = Field(default=128, strict=True, ge=1, le=1024, description="每个候选与每个邻件的间距求解次数上限")

    @model_validator(mode="after")
    def mounts(self):
        _right_handed(self.frame)
        seats = {m.name for m in self.members if m.minimum_support_mm2}
        if not seats or len({m.name for m in self.members}) != len(self.members):
            raise ValueError("provide a support and unique member names")
        if any(g.seat not in seats for g in self.guides.values()):
            raise ValueError("guide is not on a declared support")
        for member in self.members:
            _right_handed(member.pose)
        if len({t.name for t in self.trims}) != len(self.trims):
            raise ValueError("duplicate resized plate name")
        return self

    def pose(self, thickness):
        frame = [list(r) for r in self.frame]+[[0., 0., 0., 1.]]
        return matmul(frame, translate(0, 0, -thickness if self.face == "top" else 0))[:3]


def resized(request: AdjustablePlate, trial, trim: PlateTrim):
    original = request.blank
    doc = original.model_dump(mode="json", exclude_none=True)
    part = resolve_part(original)
    if part.profile.shape != "rect" or trim.name in (part.name, part.part_no):
        raise ValueError("resizing requires rectangular stock and a new identifier")
    profile = doc["base"]["profile"]
    dims = (trim.width_mm, trim.height_mm)
    if tuple(part.bbox.size[:2]) == dims or any(a > b for a, b in zip(dims, part.bbox.size)):
        raise ValueError("only reductions in blank size are allowed")
    for key, value in zip(("width", "height"), dims):
        parameter = profile[key]
        if isinstance(parameter, str) and parameter in doc.get("parameters", {}):
            doc["parameters"][parameter] = value
        else:
            profile[key] = value
    doc.update(name=trim.name, part_no=trim.name)
    blank = PartSpec.model_validate(doc)
    check = resolve_part(blank)
    if (check.thickness != part.thickness or check.holes != part.holes or check.references != part.references
            or check.profile.data != dict(part.profile.data, width=dims[0], height=dims[1])):
        raise ValueError("trim changed a linked dimension, mounting feature or datum")
    # Evidence for a different size does not approve a new variant.
    method = next(m for m in request.methods if m.code == trial)
    method = method.model_copy(update=dict(safety="unknown", residual_risk=None, total_cost_minor=None,
                                           manufacturing_difficulty=None, installation_difficulty=None))
    variant = request.model_copy(update=dict(blank=blank, reference=None, reference_shift_mm=(0., 0., 0.),
                                            methods=[method], trial_code=trial))
    return design_adjustable_plate(variant)

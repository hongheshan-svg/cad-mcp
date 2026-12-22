"""A saddle ear and a separated blind pilot, measured at the same installed pose."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .port_order import FixedPart, Shift
from .slot_layout import Allowance, Length


class SteppedCollar(Strict):
    foot_diameter_mm: Length
    foot_height_mm: Length
    flange_diameter_mm: Length
    flange_height_mm: Length
    bore_mm: Length


class CollarStudy(Strict):
    """Smaller contact face toward the bent ear. The original hole pair stays put."""
    options: dict[Label, SteppedCollar] = Field(min_length=1, max_length=12)
    shank_min_mm: Length = Field(description="垫圈孔内杆径下限，用于估算最大浮动。外包杆径上限由 shank_mm 给出")
    radial_error_mm: Allowance = Field(description="每个垫圈半径的误差上界，含倒角和相对孔的偏心")
    height_error_mm: Allowance = Field(description="垫圈每段轴向误差上界")
    minimum_land_mm: Length = Field(description="偏心后夹片孔外连续支承环的最小径向宽度")
    export: Label | None = None
    part_no: Label
    material: Label
    surface_treatment: Label
    revision: Label

    @model_validator(mode="after")
    def geometry(self):
        if self.export is not None and self.export not in self.options:
            raise ValueError("choose a declared collar")
        for item in self.options.values():
            if not item.bore_mm < item.foot_diameter_mm < item.flange_diameter_mm:
                raise ValueError("expected bore < foot < flange")
            if min(item.foot_height_mm, item.flange_height_mm) <= self.height_error_mm + 1e-6:
                raise ValueError("nonpositive step height after tolerance")
        return self


def collar_job(study, item):
    from .detailing import check_drawing, plan_part_drawing
    from .ir import DrawingSpec, PartSpec
    from .ir.resolve import resolve_part
    from .rules import check_part

    part = PartSpec(name="SaddleCollar", title="夹片阶梯垫圈", part_no=study.part_no,
                    material=study.material, surface_treatment=study.surface_treatment,
                    parameters=dict(FootD=item.foot_diameter_mm, FootH=item.foot_height_mm,
                                    FlangeD=item.flange_diameter_mm, FlangeH=item.flange_height_mm,
                                    BoreD=item.bore_mm),
                    base=dict(type="shaft", steps=[dict(length="FootH", diameter="FootD"),
                                                   dict(length="FlangeH", diameter="FlangeD")],
                              bores=[dict(diameter="BoreD")]))
    # Keep the axial section readable on small washers without overflowing A3.
    scale = next((s for s in (20, 10, 5, 2) if item.flange_diameter_mm*s <= 190
                  and (item.foot_height_mm+item.flange_height_mm)*s <= 140), "auto")
    drawing = DrawingSpec(model=part.name, sheet="A3", orientation="landscape", scale=scale,
                          title_block=dict(Project="Saddle", revision=study.revision, designer="AI"),
                          notes=["小端朝夹片，大端朝螺钉头。",
                                 f"试算各半径误差含偏心和倒角，合计不超过 {study.radial_error_mm:g} mm。",
                                 f"两段高度各按 ±{study.height_error_mm:g} mm 试算，尺寸公差待定。",
                                 "几何试件，未经强度和预紧复核，禁止投产。"]).for_ai()
    model = resolve_part(part)
    findings = check_part(model) + check_drawing(plan_part_drawing(drawing, model, frame_left_mm=25))
    if any(row["severity"] == "error" for row in findings):
        raise ValueError(f"collar trial checks failed {findings}")
    return dict(part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"),
                volume_mm3=model.volume_mm3, findings=findings)


class SaddleJoint(Strict):
    basis: Label
    collars: CollarStudy | None = Field(None, description="保持原孔位，比较朝夹片一侧收小的阶梯垫圈")
    ear: FixedPart
    receiver: FixedPart
    obstacles: dict[Label, FixedPart] = Field(default_factory=dict, max_length=12)
    center_mm: Shift = Field(description="夹片外支承面与通孔轴线交点，装配坐标")
    outward: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    clearance_diameter_mm: Length
    pilot_diameter_mm: Length
    shank_mm: Length
    head_diameter_mm: Length
    head_height_mm: Length
    approach_mm: Length = Field(description="从座面向外核验的直线装入长度，须容纳整枚螺钉")
    driver_diameter_mm: Length = Field(description="自头顶向外的同轴工具直径上界")
    lengths_mm: list[Length] = Field(min_length=1, max_length=24)
    export_offset: Label | None = Field(None, description="仅复建一个候选孔对，返回原零件坐标系的两个 STEP 试件")
    minimum_projection_mm: Length = Field(description="最小伸入量假设，不等于有效旋合")
    axial_loss_mm: Allowance
    radial_loss_mm: Allowance
    pilot_web_mm: Length = Field(description="试移后直孔段外的最小实体环带")
    offsets_mm: dict[Label, Shift] = Field(default_factory=dict, max_length=24,
        description="夹片孔和配对底孔同时横移，装配姿态不变。仅供重新设计毛坯。")

    @model_validator(mode="after")
    def limits(self):
        if not self.pilot_diameter_mm < self.shank_mm < self.clearance_diameter_mm < self.head_diameter_mm:
            raise ValueError("expected pilot < shank < clearance hole < head")
        if self.approach_mm < max(self.lengths_mm)+self.head_height_mm:
            raise ValueError("approach does not cover insertion of the longest screw")
        if len(set(self.lengths_mm)) != len(self.lengths_mm):
            raise ValueError("duplicate candidate length")
        if self.collars and self.collars.shank_min_mm > self.shank_mm:
            raise ValueError("minimum shank exceeds the declared envelope")
        axis = "XYZ".index(self.outward[1])
        if any(offset[axis] != 0 for offset in self.offsets_mm.values()):
            raise ValueError("require shifts normal to the screw axis")
        if self.export_offset is not None and (self.export_offset not in self.offsets_mm
                                               or not any(self.offsets_mm[self.export_offset])):
            raise ValueError("choose a declared nonzero trial shift")
        return self

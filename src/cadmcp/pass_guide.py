"""Size a straight, centered pass-through guide from a product width envelope."""
from decimal import Decimal
from typing import Annotated

from pydantic import Field, StrictBool, StringConstraints, model_validator

from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .rules import check_part

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Length = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class PassGuide(Strict):
    project: Text
    revision: Text
    part_no: Text
    material: Text
    product_source: Text
    process_source: Text
    centered_parallel: StrictBool
    product_min_mm: Length
    product_max_mm: Length
    min_side_gap_mm: Length
    max_total_play_mm: Length
    width_deviation_mm: Length = Field(description="成品槽全宽的对称偏差绝对值，非单侧偏差")
    length_mm: Length
    side_mm: Length
    floor_mm: Length
    depth_mm: Length

    @model_validator(mode="after")
    def validate_limits(self):
        if self.product_min_mm > self.product_max_mm:
            raise ValueError("产品最小外宽超过最大外宽")
        if self.side_mm * 2 <= self.width_deviation_mm:
            raise ValueError("最大槽宽已用尽名义侧壁")
        return self


def plan_pass_guide(request: PassGuide, *, selected_width: Decimal | None = None) -> dict:
    result = dict(inputs=request.model_dump(mode="json"), production_release=False, jobs=[])
    if not request.centered_parallel:
        return dict(result, status="unproven", reason="需先核算进料偏心、转角和单侧余量")

    # Compare decimal limits before materializing the floating point CAD parameters.
    lo, hi, gap, play, dev = (Decimal(str(x)) for x in (
        request.product_min_mm, request.product_max_mm, request.min_side_gap_mm,
        request.max_total_play_mm, request.width_deviation_mm))
    lower, upper = hi + 2 * gap + dev, lo + play - dev
    result["nominal_limits_mm"] = [float(lower), float(upper)]
    if lower > upper:
        return dict(result, status="infeasible", reason="满足最小单侧间隙所需的槽宽超过总游隙允许上限",
                    conflict_mm=float(lower - upper))

    width = lower if selected_width is None else selected_width
    if not lower <= width <= upper:
        return dict(result, status="unproven", reason="选定槽宽超出允许区间")

    part = PartSpec(name="PassGuide", part_no=request.part_no, title="直通导向试件", material=request.material,
                    parameters=dict(TrackL=request.length_mm, SlotW=float(width), Side=request.side_mm,
                                    Floor=request.floor_mm, GuideDepth=request.depth_mm,
                                    Outside="SlotW+2*Side", Thick="Floor+GuideDepth"),
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="rect", width="TrackL", height="Outside")),
                    features=[dict(feature="pocket", name="Channel", depth="GuideDepth",
                                   profile=dict(shape="rect", width="TrackL", height="SlotW"),
                                   width_tolerance=dict(lower=-float(dev), upper=float(dev)))])
    sheet = DrawingSpec(model=part.name, sections="auto", notes=[
        "仅供试验，禁止投产。", "进料沿槽长方向，名义槽宽 [[=SlotW]] mm。"],
        title_block=dict(Project=request.project, revision=request.revision, designer="AI"))
    findings = check_part(resolve_part(part))
    if any(f["severity"] == "error" for f in findings):
        return dict(result, status="unproven", reason="零件规则检查未通过", findings=findings)
    return dict(result, status="hold", findings=findings, minimum_side_gap_mm=float((width - dev - hi) / 2),
                maximum_total_play_mm=float(width + dev - lo),
                jobs=[dict(part=part.model_dump(mode="json"), drawing=sheet.model_dump(mode="json"))],
                pending=["实测进料姿态与接触面", "校核材料、承载、磨损、加工与安装接口", "试画及原生图复核"])

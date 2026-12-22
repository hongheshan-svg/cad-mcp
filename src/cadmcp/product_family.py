"""Compare alternative workpieces in one process frame without merging their solids."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_DOWN
import math
import re
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .end_plate import EndPlate
from .guide_mount import GuideMount, check_mount_exports, mount_guide
from .ir.common import Strict
from .learn.step_pair import _bounds, _volume
from .learn.tripod import Coordinate, Distance, SupportVariant, load_variants
from .pass_guide import PassGuide, plan_pass_guide
from .pickup_plate import PickupPlate


class ProductVariant(SupportVariant):
    name: Label
    pose_basis: Label = Field(description="STEP 到工艺坐标系的姿态依据，+X 进料，+Z 向上")


Allowance = Annotated[float, Field(strict=True, ge=0, le=10000, allow_inf_nan=False)]


class GuideTrial(Strict):
    part_no: Label
    material: Label
    basis: Label
    length_mm: Distance
    depth_mm: Distance
    side_mm: Distance
    floor_mm: Distance
    width_deviation_mm: Distance
    nominal_increment_mm: Distance = Field(description="名义槽宽取可行区间内最接近中点的步距倍数")
    length_loss_mm: Allowance = Field(description="有效导向长度最大损失，含倒角等")
    depth_loss_mm: Allowance = Field(description="有效侧壁高度最大损失，含产品抬升等")
    profile_error_mm: Allowance = Field(description="产品实际轮廓相对名义实体的双向最大点位偏差，含测量误差")
    center_error_mm: Allowance = Field(description="围绕名义包围盒中心转动，中心最大横向偏移")
    yaw_deg: float = Field(strict=True, ge=0, lt=90, allow_inf_nan=False)
    min_side_gap_mm: Distance | None = None
    max_total_play_mm: Distance | None = None


class BuiltGuide(Strict):
    file: Label
    sha256: Digest


class ProductFamily(Strict):
    project: Label
    revision: Label
    process: Label
    process_sha256: Digest
    pages: list[Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1, max_length=40)
    variants: list[ProductVariant] = Field(min_length=1, max_length=8)
    operation_anchor: Label | None = None
    count_anchor: Label | None = None
    gap_anchor: Label | None = None
    play_anchor: Label | None = None
    guide: GuideTrial | None = None
    mount: GuideMount | None = None
    built_guide: BuiltGuide | None = None
    built_base: BuiltGuide | None = None
    built_gauge: BuiltGuide | None = None
    learning_cuts_x_mm: list[Coordinate] | None = Field(None, min_length=1, max_length=8)
    learning_refinement: int = Field(0, strict=True, ge=0, le=3, description="只细分求交矛盾区间的最大层数")
    end_plate: EndPlate | None = None
    built_end_plate: BuiltGuide | None = None
    pickup_plate: PickupPlate | None = None
    built_pickup_plate: BuiltGuide | None = None

    @model_validator(mode="after")
    def distinct(self):
        cuts = self.learning_cuts_x_mm
        if self.learning_refinement and not cuts:
            raise ValueError("refinement requires learning cuts")
        if cuts and (cuts != sorted(set(cuts)) or len(self.variants) < 2):
            raise ValueError("need increasing learning cuts and multiple variants")
        if self.built_end_plate and not self.end_plate:
            raise ValueError("missing end plate design")
        if self.built_pickup_plate and not self.pickup_plate:
            raise ValueError("missing pickup design")
        if self.pickup_plate and (self.end_plate or self.guide or self.gap_anchor or self.play_anchor):
            raise ValueError("separate pickup contact from guide and end clearance")
        if self.end_plate and (self.guide or self.gap_anchor or self.play_anchor):
            raise ValueError("separate end clearance from guide limits")
        if (self.built_guide or self.mount) and not self.guide:
            raise ValueError("supply the design inputs to compare an exported guide")
        if (self.built_base or self.built_gauge or (self.mount and self.built_guide)) and not (
                self.built_base and self.built_gauge and self.built_guide and self.mount):
            raise ValueError("a mounted comparison requires the interface and all three STEP exports")
        anchors = [a for a in (self.operation_anchor, self.count_anchor, self.gap_anchor, self.play_anchor) if a]
        if len(set(anchors)) != len(anchors):
            raise ValueError("process operation, count and limits must be distinct paragraphs")
        if len({v.name.casefold() for v in self.variants}) != len(self.variants):
            raise ValueError("duplicate variant name")
        if len({v.sha256 for v in self.variants}) != len(self.variants):
            raise ValueError("do not count copies of one STEP as distinct product variants")
        return self


_COUNT = re.compile(r"(?:[\u4e00-\u9fff]{0,12}(?:工艺|流程)[-—]?)?兼容\s*([1-9][0-9]?)\s*款(?:产品|规格)?(?:示意图)?[。:：]?")
_MM = r"\s*([0-9]{1,5}(?:\.[0-9]{1,6})?)\s*(?:mm|毫米)[。.]?"
_LIMITS = {
    "min_side_gap_mm": ("gap_anchor", re.compile(r"(?:最小)?单侧间隙\s*(?:≥|>=|不小于|不低于)" + _MM)),
    "max_total_play_mm": ("play_anchor", re.compile(r"(?:最大)?横向总游隙\s*(?:≤|<=|不大于|不超过)" + _MM)),
}


def _candidates(paragraphs):
    # Preserve competing clauses, even when they quote the same number.
    patterns = {"count_anchor": _COUNT, **dict(_LIMITS.values())}
    return {key: {a: float(m[1]) for a, text in paragraphs.items()
                  if (m := pattern.fullmatch(text)) and 0 < float(m[1]) <= 10000}
            for key, pattern in patterns.items()}


def _limits(request, paragraphs):
    def selected(anchor):
        if anchor not in paragraphs:
            raise ValueError(f"missing process anchor {anchor}")
        return paragraphs[anchor]

    operation = selected(request.operation_anchor) if request.operation_anchor else None
    candidates = _candidates(paragraphs)
    if request.operation_anchor and any(request.operation_anchor in choices for choices in candidates.values()):
        raise ValueError("a dimension or variant count is not an operation")
    expected = candidates["count_anchor"].get(request.count_anchor)
    if request.count_anchor and expected is None:
        raise ValueError("expected a single explicit product count")
    values = dict(operation=operation, expected_variants=expected, candidates=candidates)
    for key, (field, _) in _LIMITS.items():
        anchor = getattr(request, field)
        value = getattr(request.guide, key, None)
        if anchor:
            measured = candidates[field].get(anchor)
            if measured is None:
                raise ValueError(f"missing or ambiguous process constraint for {field}")
            if value is not None and measured != value:
                raise ValueError(f"{key} conflicts with process document")
            value = measured
        elif candidates[field]:
            # Explicit numbers cannot silently supersede a recognized document limit.
            value = None
        values[key] = value
    return values


def _peak(a, b, yaw):
    # max(a*cos(t)+b*sin(t)) can lie strictly inside the yaw interval.
    angle = min(yaw, math.atan2(b, a))
    return a * math.cos(angle) + b * math.sin(angle)


def _round_out(value, up):
    return Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_CEILING if up else ROUND_FLOOR)


def _screen(row, trial, gap, play):
    length, width, height = row["size_xyz_mm"]
    angle = math.radians(trial.yaw_deg)
    error = 2 * trial.profile_error_mm
    # The two points at opposite lateral extrema need not have the same X.
    minimum = _round_out(width * math.cos(angle) - length * math.sin(angle) - error, False)
    maximum = _round_out(_peak(width, length, angle) + error + 2 * trial.center_error_mm, True)
    required_length = _round_out(_peak(length, width, angle) + error, True)
    required_height = _round_out(height + error, True)
    dev = Decimal(str(trial.width_deviation_mm))
    lower = maximum + 2 * Decimal(str(gap)) + dev
    upper = minimum + Decimal(str(play)) - dev
    row.update(required_length_mm=float(required_length), required_height_mm=float(required_height),
               minimum_span_mm=float(minimum), centered_envelope_mm=float(maximum),
               nominal_limits_mm=[float(lower), float(upper)])
    issues = []
    if required_length > Decimal(str(trial.length_mm)) - Decimal(str(trial.length_loss_mm)):
        issues.append("有效长度不能覆盖整个产品")
    if required_height > Decimal(str(trial.depth_mm)) - Decimal(str(trial.depth_loss_mm)):
        issues.append("侧壁未覆盖产品全高，不能以整件外宽保证游隙")
    if minimum <= 0 or lower > upper:
        issues.append("按当前轮廓、偏转及游隙界限无法证明可行")
    row["issues"] = issues
    return minimum, maximum, lower, upper


def _groups(rows, bounds):
    """Minimum number of points covering closed intervals, before cost or changeover review."""
    left = sorted(range(len(rows)), key=lambda i: bounds[i][3])
    groups = []
    while left:
        point = bounds[left[0]][3]
        indices = [i for i in left if bounds[i][2] <= point]
        groups.append(dict(variants=[rows[i]["name"] for i in indices],
                           nominal_limits_mm=[float(max(bounds[i][2] for i in indices)), float(point)]))
        left = [i for i in left if i not in indices]
    return groups


def _check_export(solid, trial, width, rows, bodies, sites):
    """Compare the actual export in its original coordinate frame, then seat each variant separately."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .learn.step_pair import _common, _mounted
    from .learn.step_sections import _compare_solid

    length, floor, depth = trial.length_mm, trial.floor_mm, trial.depth_mm
    outside = width + 2 * trial.side_mm
    stock = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -outside/2, 0), length, outside, floor + depth).Solid()
    cut = BRepPrimAPI_MakeBox(gp_Pnt(-length/2-1, -width/2, floor), length + 2, width, depth + 1).Solid()
    op = BRepAlgoAPI_Cut(stock, cut)
    if not op.IsDone() or op.Shape().IsNull():
        raise ValueError("failed to construct reference guide")
    expected = op.Shape()
    for site in sites:
        x, y, _ = site["entry_mm"]
        for z, diameter in ((-1, site["clearance_diameter_mm"]), (site["web_mm"], site["seat_diameter_mm"])):
            axis = gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1))
            tool = BRepPrimAPI_MakeCylinder(axis, diameter/2, floor+depth+2).Solid()
            expected = BRepAlgoAPI_Cut(expected, tool).Shape()
    comparison = _compare_solid(solid, expected)
    placements = []
    for row, body in zip(rows, bodies, strict=True):
        x, y, _ = row["center_xyz_mm"]
        low, _ = _bounds(body)
        matrix = [[1, 0, 0, -x], [0, 1, 0, -y], [0, 0, 1, floor-low[2]]]
        placed = _mounted(body, matrix)
        overlap = _common(solid, placed)
        placements.append(dict(name=row["name"], translation_mm=[r[3] for r in matrix], overlap_mm3=overlap))
    return dict(solid=comparison, centered_trials=placements,
                matched=comparison["matched"] and all(r["overlap_mm3"] == 0 for r in placements))


def plan_family(paths, paragraphs, request, *, exports=None, common_paths=()):
    limits = _limits(request, paragraphs)
    bodies, bindings = load_variants(paths, request)
    rows = []
    for v, body, units in zip(request.variants, bodies, bindings, strict=True):
        lo, hi = _bounds(body)
        spans = [b-a for a, b in zip(lo, hi)]
        if not all(0 < x <= 10000 for x in spans) or _volume(body) <= 0:
            raise ValueError("expected positive product dimensions and volume")
        rows.append(dict(name=v.name, sha256=v.sha256, units=units, size_xyz_mm=spans,
                         center_xyz_mm=[(a+b)/2 for a, b in zip(lo, hi)]))
    pending = []
    report = dict(request=request.model_dump(mode="json"), paragraphs=paragraphs, limits=limits,
                  variants=rows, jobs=[], status="unproven", pending=pending, production_release=False)
    if not limits["operation"]:
        pending.append("从原文指定工序及各产品的适用性")
    if limits["expected_variants"] != len(rows):
        pending.append("核对工艺要求的规格数量与独立产品文件")
    if request.learning_cuts_x_mm:
        from .learn.product_bands import plan_bands
        report["learning"] = plan_bands(bodies, request.variants, request.learning_cuts_x_mm,
                                        refinement=request.learning_refinement)
    if request.end_plate:
        from .end_plate import plan_end_plate
        return report if pending else plan_end_plate(report, request, bodies, exports)
    if request.pickup_plate:
        from .pickup_plate import plan_pickup
        return report if pending else plan_pickup(report, request, bodies, exports, common_paths)
    if not (trial := request.guide):
        pending.append("仅测量产品，未提供导向设计工况")
        return report
    gap, play = limits["min_side_gap_mm"], limits["max_total_play_mm"]
    if gap is None or play is None:
        pending.append("核对最小单侧间隙、最大横向总游隙，已识别的候选约束须选择适用原文")
    if pending:
        return report
    bounds = [_screen(row, trial, gap, play) for row in rows]
    if any(row["issues"] for row in rows):
        pending.append("逐款核实侧壁覆盖和宽度界限，必要时按实际接触带重新测量")
        return report
    # Group only on widths the declared manufacturing grid can actually represent.
    tick = Decimal(str(trial.nominal_increment_mm))
    discrete = []
    for row, (lo, hi, a, b) in zip(rows, bounds, strict=True):
        start = (a / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        end = (b / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        if start > end:
            row["issues"].append("可行区间内没有符合指定加工步距的名义槽宽")
        discrete.append((lo, hi, start, end))
    if any(row["issues"] for row in rows):
        pending.append("核对加工步距，不能自动放宽间隙或游隙")
        return report
    report["groups"] = _groups(rows, discrete)
    if len(report["groups"]) > 1:
        pending.append("没有共同的保守槽宽区间，核对分组换型或可调导向方案")
        return report
    # Feed the two limiting virtual widths into the existing centered trial generator.
    low = min(b[0] for b in bounds)
    high = max(b[1] for b in bounds)
    lower = max(b[2] for b in bounds)
    upper = min(b[3] for b in bounds)
    # Maximize the smaller of the two width reserves. A tie saves stock.
    chosen = ((lower + upper) / (2*tick)).to_integral_value(rounding=ROUND_HALF_DOWN) * tick
    report["choice"] = dict(nominal_mm=float(chosen), lower_reserve_mm=float(chosen-lower),
                            upper_reserve_mm=float(upper-chosen))
    candidate = plan_pass_guide(PassGuide(
        project=request.project, revision=request.revision, part_no=trial.part_no, material=trial.material,
        product_source=",".join(v.sha256 for v in request.variants),
        process_source=request.process_sha256 + "#" + request.operation_anchor, centered_parallel=True,
        product_min_mm=float(low), product_max_mm=float(high), min_side_gap_mm=gap, max_total_play_mm=play,
        width_deviation_mm=trial.width_deviation_mm, length_mm=trial.length_mm, depth_mm=trial.depth_mm,
        side_mm=trial.side_mm, floor_mm=trial.floor_mm), selected_width=chosen)
    report.update({k: v for k, v in candidate.items() if k not in ("inputs", "pending")})
    pending.extend(candidate.get("pending", []))
    if request.mount and report["jobs"]:
        mount_guide(report, request)
    if request.built_guide and report["jobs"]:
        from .learn.step_scene import _StepSources

        reader = _StepSources()
        solid = reader[exports["built_guide"], request.built_guide.sha256]
        params = report["jobs"][0]["part"]["parameters"]
        blank = trial.model_copy(update={"side_mm": params["Side"]})
        report["export_check"] = _check_export(solid, blank, params["SlotW"], rows, bodies,
                                               report.get("required_mounting_sites", []))
        if request.built_base:
            result = check_mount_exports(request, report, solid, reader[exports["built_base"], request.built_base.sha256],
                                         reader[exports["built_gauge"], request.built_gauge.sha256])
            report["export_check"]["installation"] = result
            report["export_check"]["matched"] &= result["matched"]
        if not report["export_check"]["matched"]:
            report.update(status="unproven", jobs=[])
            for key in ("assembly", "assembly_drawing", "required_mounting_sites"):
                report.pop(key, None)
            pending.append("导出实体与设计不一致或产品居中试放存在实体干涉")
    pending.append("仅核对整件进入直段且保持水平时的横向包络，另验进出口、姿态保持、支承和换型成本")
    return report

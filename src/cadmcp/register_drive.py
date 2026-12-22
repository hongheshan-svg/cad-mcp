"""Axial float, selective shim coverage and kinematics for a captured adjustment screw."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .slide_register import Limits, SlideRegister


class DriveThread(Strict):
    basis: Label
    major_mm: Length
    pilot_mm: Length
    pitch_mm: Length
    starts: int = Field(ge=1, le=8, strict=True)
    hand: Literal["right", "left"]
    span_mm: tuple[Coordinate, Coordinate] = Field(description="按原模型世界 X 受控的可用牙段，另扣不完整牙")
    lost_mm: Length
    minimum_mm: Length

    @model_validator(mode="after")
    def valid(self):
        if self.pilot_mm >= self.major_mm or self.span_mm[1] <= self.span_mm[0]:
            raise ValueError("expected a smaller pilot and increasing thread interval")
        return self


class RegisterDrive(Strict):
    basis: Label
    mechanism: SlideRegister = Field(description="other_play_mm 包含除本次新增轴向窜动以外的全部回差")
    rod: FixedPart
    nut: FixedPart
    drive: DriveThread
    retention: DriveThread
    shoulder_limits_mm: dict[Label, Limits] = Field(
        min_length=1, max_length=16, description="不同版本头下至尾肩的上下限，不能跨版合并成单一公差")
    frame_pm_mm: Length
    min_float_mm: Length = Field(description="装好后最小剩余轴向自由量")
    reading_pm_mm: Length = Field(description="实测未配垫间隙的误差上界")
    shim_pm_mm: Length
    shim_stock_mm: list[Length] = Field(min_length=1, max_length=512)
    shim_material: Label = Field(description="试算材料，仅用于建模和质量估算")
    shim_part_no: Label
    shim_id_mm: Length
    shim_od_mm: Length
    radial_allowance_mm: Length = Field(description="垫片径向定位与尺寸偏差总预算")
    include_step: bool = False

    @model_validator(mode="after")
    def valid(self):
        if not self.retention.major_mm < self.drive.major_mm < self.shim_id_mm < self.shim_od_mm:
            raise ValueError("unexpected journal or ring diameters")
        if (any(a > b for a, b in self.shoulder_limits_mm.values())
                or len(set(self.shim_stock_mm)) != len(self.shim_stock_mm)
                or min(self.shim_stock_mm) <= self.shim_pm_mm):
            raise ValueError("invalid revision interval or shim inventory")
        return self


_ROUND_OFF = 1e-10  # mm, absorbs cancellation at closed interval endpoints


def _uncovered(low, high, ranges):
    """Complement of closed reading intervals, including isolated point requests."""
    cursor, covered, gaps = low, False, []
    for a, b in sorted(ranges):
        if b < low-_ROUND_OFF or a > high+_ROUND_OFF:
            continue
        if a > cursor+_ROUND_OFF:
            gaps.append([cursor, min(a, high)])
        covered = True
        cursor = max(cursor, b)
    if not covered or cursor < high-_ROUND_OFF:
        gaps.append([cursor, high])
    return gaps


def screen_axial_play(q, fit, width, bare):
    register = q.mechanism
    slope = fit["derivative_lower_mm_per_rad"]
    prior = fit["candidates"][register.trial_key]["total_play_mm"]
    max_float = slope*math.radians(register.max_reversal_deg)-prior
    low = q.min_float_mm
    pad = q.reading_pm_mm+q.shim_pm_mm
    rows, options, windows = [], [], []
    for thickness in sorted(q.shim_stock_mm):
        left, right = thickness+low+pad, thickness+max_float-pad
        if left <= right:
            windows.append((left, right))
        residual = bare-thickness
        row = dict(thickness_mm=thickness, reading_interval_mm=[left, right] if left <= right else None,
                   float_limits_mm=[residual-pad, residual+pad],
                   fits=left <= right and left-_ROUND_OFF <= bare <= right+_ROUND_OFF)
        if row["fits"]:
            options.append((abs(residual-(low+max_float)/2), thickness, row))
        rows.append(row)
    versions = {}
    for key, (a, b) in q.shoulder_limits_mm.items():
        gap = [a-width-q.frame_pm_mm, b-width+q.frame_pm_mm]
        readings = [gap[0]-q.reading_pm_mm, gap[1]+q.reading_pm_mm]
        gaps = _uncovered(*readings, windows)
        versions[key] = dict(bare_limits_mm=gap, reading_limits_mm=readings,
                             single_shims_mm=[r["thickness_mm"] for r in rows if
                                              gap[0]-r["thickness_mm"]-q.shim_pm_mm >= low and
                                              gap[1]-r["thickness_mm"]+q.shim_pm_mm <= max_float],
                             uncovered_readings_mm=gaps, selective_coverage=not gaps)
    choice = min(options)[-1] if options else None
    return dict(unshimmed_mm=bare, non_axial_play_mm=prior,
                bare_reversal_upper_deg=math.degrees((prior+bare)/slope),
                allowable_float_mm=[low, max_float], inventory=rows, revisions=versions, trial=choice,
                trial_reversal_upper_deg=(math.degrees((prior+choice["float_limits_mm"][1])/slope)
                                          if choice else None), actual_reading_verified=False)


def shim_job(q, length):
    from .ir import DrawingSpec, PartSpec
    from .ir.resolve import resolve_part
    from .rules import check_part, summarize

    part = PartSpec(name="TrialThrustShim", title="调节杆轴向垫片试件", part_no=q.shim_part_no,
                    material=q.shim_material, surface_treatment="待核",
                    parameters=dict(Outer=q.shim_od_mm, Bore=q.shim_id_mm, Thickness=length),
                    base=dict(type="extrude", profile=dict(shape="circle", diameter="Outer"), thickness="Thickness"),
                    features=[dict(feature="hole", name="BoreCut", face="top", type="simple",
                                   size="Bore", depth="through", positions=[[0, 0]])])
    resolved = resolve_part(part)
    sheet = DrawingSpec(model=part.name, name=part.name+"_Review", sheet="A3", sections="none",
                        title_block=dict(revision="TRIAL", designer="AI"),
                        notes=["间隙试算，禁止加工或采购。", "材料、厚度偏差、承压和耐磨性待核。"]).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload(),
                checks=summarize(check_part(resolved)), volume_mm3=resolved.volume_mm3,
                mass_kg=resolved.mass_kg, production_release=False)


def screw_offsets(thread, slide_dx, rod_dx):
    # Positive right-hand rotation advances a free screw along +X.
    # With the rod captive its non-rotating follower travels in the opposite sense.
    lead = thread.pitch_mm*thread.starts
    turns = (rod_dx-slide_dx)/lead*(1 if thread.hand == "right" else -1)
    if abs(turns) > 1e5:
        raise ValueError("excessive drive travel")
    return dict(lead_mm=lead, turns=turns, phase_deg=math.remainder(turns, 1.)*360,
                slide_offset_mm=slide_dx, rod_offset_mm=rod_dx, relative_turns_only=True)

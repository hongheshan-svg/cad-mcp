"""Axial closure of a moving, double-nut damper with a fixed collar and a stationary stop."""
from fractions import Fraction
from typing import Annotated

from pydantic import Field, model_validator

from .damper_pair import DamperPair
from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .guided_axis import GuidedAxis, plan_guided_axis
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .locknut_access import GaugeSize


_Coord = Annotated[float, Field(strict=True, ge=-1e7, le=1e7)]
_Positive = Annotated[float, Field(strict=True, gt=0, le=1e6)]
_Interval = tuple[_Coord, _Coord]


class ProjectionGauge(Strict):
    part_no: Label
    material: Label
    width_mm: _Positive
    thickness_mm: _Positive


class DamperMember(Strict):
    path: Label
    source: RouteExport


class DamperEvidence(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    reference_frame_mm: list[list[float]]
    damper: DamperMember
    collar: DamperMember
    seat: DamperMember
    stop: DamperMember


class DamperAccess(GaugeSize):
    """One shared off-machine profile, checked at each of two hexagons separately."""
    swing_deg: float = Field(gt=0, le=90, allow_inf_nan=False)
    phase_error_deg: float = Field(gt=0, le=30, allow_inf_nan=False)
    alternate_nose_mm: _Positive | None = None
    pair: DamperPair | None = None
    neighbors: dict[Label, RouteExport] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def bounded_swing(self):
        if self.pair and self.pair.trial and (not self.saved or self.pair.trial.part_no == self.part_no):
            raise ValueError("paired trial needs a saved gauge and a distinct assembly number")
        if self.swing_deg + self.phase_error_deg > 90:
            raise ValueError("swing plus clocking uncertainty must not exceed 90 degrees")
        if self.alternate_nose_mm is not None and not self.alternate_nose_mm < self.nose_mm:
            raise ValueError("alternate registration must reduce nose length at fixed slot depth")
        return self


class DamperSetting(Strict):
    """All coordinates follow the positive extension direction in the saved assembly."""
    basis: Label
    drive: GuidedAxis
    seat_mm: _Interval
    rear_nut_mm: _Interval
    front_nut_mm: _Interval
    collar_mm: _Interval
    free_tip_mm: _Coord
    stop_face_mm: _Coord
    rear_adjustment_mm: _Interval
    compression_mm: _Interval
    min_collar_gap_mm: _Positive
    end_reserve_mm: _Positive
    error_mm: Annotated[float, Field(strict=True, ge=0, le=1e6)]
    gauge: ProjectionGauge | None = None
    evidence: DamperEvidence | None = None
    access: DamperAccess | None = None

    @model_validator(mode="after")
    def layout(self):
        if self.access and (not self.evidence or (self.gauge and self.gauge.part_no == self.access.part_no)):
            raise ValueError("access needs an assembly and its own gauge number")
        a, b = self.rear_nut_mm
        c, d = self.front_nut_mm
        e, f = self.collar_mm
        if not (a < b < c < d == e < f < self.free_tip_mm and self.seat_mm[0] < self.seat_mm[1]):
            raise ValueError("require distinct nuts, a front nut touching its collar and a projecting free tip")
        i, j = self.rear_adjustment_mm
        lo, hi = self.compression_mm
        if not i <= 0 <= j or not 0 < lo <= hi:
            raise ValueError("declare rear adjustment about zero and a positive compression interval")
        window = self.drive.required_offsets_mm
        if (self.drive.extends_toward != "+" or self.drive.stops or not window
                or not window[0] <= 0 <= window[1]):
            raise ValueError("require a positive direct drive, reference in range and no other stops")
        return self


def _gauge(g, tip, collar):
    # Side profile for comparison off the machine. Its two lengths are measured
    # from one datum. The strip widths are unrelated to damper diameters.
    part = PartSpec(name="ProjectionGauge", part_no=g.part_no, title="缓冲器伸出量对照样板",
                    material=g.material, surface_treatment="无",
                    parameters=dict(Width=g.width_mm, Thickness=g.thickness_mm, Tip=float(tip), Collar=float(collar)),
                    base=dict(type="extrude", thickness="Thickness", profile=dict(shape="polygon", points=[
                        [0, 0], ["Tip", 0], ["Tip", "Width/2"], ["Collar", "Width/2"],
                        ["Collar", "Width"], [0, "Width"]])))
    drawing = DrawingSpec(model=part.name, sheet="A3", scale=2., projection="first_angle",
                          views=[dict(type=t) for t in ("front", "top", "left")]+[dict(type="iso", scale=1.5)],
                          title_block=dict(designer="AI", revision="T1", Quantity="1"),
                          notes=["仅供离机轮廓对照，禁止加工、装机或据此验收。",
                                 "整条直边对应安装座朝向挡块的端面。",
                                 "长边对应自由头，短边对应止动套端面。",
                                 "假设前锁母同时贴合安装座与止动套。",
                                 "样板宽厚及材料为试算值，未核定公差。"])
    return dict(part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"))


def plan_damper_setting(request, *, snapshot=None, load=None, records=None):
    q = DamperSetting.model_validate(request)
    drive = plan_guided_axis(q.drive)

    def mm(x):
        return Fraction(str(x))

    back, front = map(mm, q.seat_mm)
    nut = mm(q.front_nut_mm[0])
    shift = front - nut
    adjustment = back - mm(q.rear_nut_mm[1]) - shift
    tip, collar = mm(q.free_tip_mm) - nut, mm(q.collar_mm[1]) - nut
    stop = mm(q.stop_face_mm)
    touch = stop - front - tip
    hard = stop - front - collar
    ext = mm(drive["reference_extension_mm"])
    error = mm(q.error_mm)
    start, required = map(mm, q.drive.required_offsets_mm)
    lower = max(required, touch + mm(q.compression_mm[0]) + error)
    upper = dict(compression=touch + mm(q.compression_mm[1]) - error,
                 collar=hard - mm(q.min_collar_gap_mm) - error,
                 drive=mm(drive["drive_offsets_mm"][1]) - mm(q.end_reserve_mm) - error,
                 guide=mm(drive["guide_offsets_mm"][1]) - mm(q.end_reserve_mm) - error)
    high = min(upper.values())
    issues = list(drive["issues"])
    if start < max(mm(drive[k][0]) for k in ("drive_offsets_mm", "guide_offsets_mm")) + mm(q.end_reserve_mm) + error:
        issues.append("insufficient_return_reserve")
    if not mm(q.rear_adjustment_mm[0]) <= adjustment <= mm(q.rear_adjustment_mm[1]):
        issues.append("rear_adjustment_out_of_range")
    if touch <= error:
        issues.append("no_proven_free_gap_at_reference")
    if high < lower:
        issues.append("empty_endpoint_window")
    geometry = None
    if q.evidence:
        from .damper_contact import measure_setting

        geometry = measure_setting(q, snapshot, load, float(shift), float(adjustment), float(touch),
                                   allow_access=not issues, records=records)
        issues.extend(geometry["issues"])
        if geometry.get("access"):
            issues.extend(geometry["access"]["issues"])
    return dict(status="hold", production_release=False, motion_authorized=False, procurement_authorized=False,
                geometry=geometry,
                issues=issues, basis=q.basis, drive=drive, saved_tip_gap_mm=float(stop-mm(q.free_tip_mm)),
                saved_nut_gap_mm=float(nut-mm(q.rear_nut_mm[1])), seat_thickness_mm=float(front-back),
                body_shift_mm=float(shift), rear_relative_shift_mm=float(adjustment),
                tip_projection_mm=float(tip), collar_projection_mm=float(collar),
                touch_offset_mm=float(touch), touch_extension_mm=float(ext+touch),
                collar_offset_mm=float(hard), collar_extension_mm=float(ext+hard),
                lower_offset_mm=float(lower), upper_offsets_mm={k: float(v) for k, v in upper.items()},
                limiting=[k for k, v in upper.items() if v == high],
                minimum_shortfall_mm=float(max(0, lower-high)),
                endpoint_extension_mm=None if issues else [float(ext+lower), float(ext+high)],
                gauge=_gauge(q.gauge, tip, collar) if q.gauge and not issues else None,
                pending=["contact_patch", "thread_range_and_retention", "compression_and_energy_rating",
                         "lateral_alignment", "other_obstacles", "installation_access", "actual_process_limits"])

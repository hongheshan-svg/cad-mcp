"""Two horizontal cups on one translating head. No credit for untested hold-up."""
from fractions import Fraction
from typing import Annotated, Literal
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_pickup import Pose
from .model_payload import DensityPayload, Magnitude, NativePayload, Positive
from .pickup_load import PickupCapacity, PickupPayload, _case
from .pickup_reselection import CupSearch
from .row_moment import Point
from .stepped_joint import _rigid_matrix

Pressure = Annotated[float, Field(strict=True, ge=0, le=101.325, allow_inf_nan=False)]


class VacuumInterval(Strict):
    end_ms: Positive
    minimum_kpa: tuple[Pressure, Pressure] = Field(description="本段两杯处压差下界，从上一段末或失源瞬间起连续覆盖，按起点头杯序")


class VacuumLoss(Strict):
    basis: Label
    evidence: Literal["trial", "measured"]
    detection_ms: Magnitude
    braking_ms: Magnitude
    securing_ms: Magnitude
    intervals: list[VacuumInterval] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def ordered(self):
        if self.required_ms <= 0 or any(b.end_ms <= a.end_ms for a, b in zip(self.intervals, self.intervals[1:])):
            raise ValueError("positive loss horizon and increasing interval ends required")
        return self

    @property
    def required_ms(self):
        exact = sum(Fraction(str(v)) for v in (self.detection_ms, self.braking_ms, self.securing_ms))
        end = float(exact)
        # Use the least representable decimal endpoint that covers the sum.
        return math.nextafter(end, math.inf) if Fraction(str(end)) < exact else end


class CupVacuum(Strict):
    basis: Label
    effective_diameter_mm: Positive | None = None
    minimum_kpa: tuple[Pressure, Pressure]
    capacity: PickupCapacity | None = None
    loss: VacuumLoss | None = None


class ArchivedAlternative(Strict):
    name: Label
    counterpart: Label
    source: RouteExport
    held_world_mm: Pose
    reported_mass_kg: Positive = Field(description="仅用于重算旧档总重，不计为随行件或实际称重")
    reported_volume_mm3: Positive
    volume_tolerance_mm3: Magnitude

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.held_world_mm)
        return self


class PayloadReference(Strict):
    basis: Label
    mass_kg: Positive
    rounding_kg: Magnitude = 0.
    alternative: ArchivedAlternative | None = None


class PickupVacuum(Strict):
    basis: Label
    up_world: Point
    payloads: dict[Label, NativePayload | DensityPayload] = Field(min_length=1, max_length=6)
    motions: dict[Label, tuple[Magnitude, Magnitude, Magnitude]] = Field(min_length=1, max_length=8,
        description="各工况沿杯心连线、面内垂向、上升方向的加速度绝对上界，mm/s²，含制动")
    factor: float = Field(strict=True, gt=1, le=100, allow_inf_nan=False)
    position_error_mm: Magnitude
    total_reference: PayloadReference | None = None
    reselection: CupSearch | None = None
    options: dict[Label, CupVacuum] = Field(min_length=1, max_length=6)

    def validate_surface(self, surface):
        if self.reselection and self.position_error_mm > surface.radial_reserve_mm:
            raise ValueError("cup search requires radial reserve covering registration error")
        if abs(math.hypot(*self.up_world)-1.) > 1e-8 or self.payloads.keys() != surface.products.keys():
            raise ValueError("provide a unit up direction and mass evidence for every product component")
        if self.total_reference and (other := self.total_reference.alternative):
            if (other.counterpart not in self.payloads or other.name in self.payloads
                    or not all(isinstance(item, NativePayload) for item in self.payloads.values())):
                raise ValueError("archive audit needs native payloads and a separate alternative")
        for name, item in self.payloads.items():
            ref = surface.products[name]
            if item.sha256 != ref.sha256 or (isinstance(item, NativePayload) and
                    (item.native_sha256, item.configuration) != (ref.native_sha256, ref.configuration)):
                raise ValueError("mass evidence does not match registered product")
        for option in self.options.values():
            if option.effective_diameter_mm and option.effective_diameter_mm > 2*surface.radius_mm:
                raise ValueError("effective diameter exceeds the registered footprint")


class _Envelope(Strict):
    factor: float
    accel_abs_mm_s2: tuple[float, float, float]


def load_case(duty, accel, mass, pitch, error, capacity=None):
    payload = PickupPayload(**{k: mass[k] for k in PickupPayload.model_fields})
    case = _case(_Envelope(factor=duty.factor, accel_abs_mm_s2=accel), payload, mass["center_mm"],
                 0., (-pitch/2, pitch/2), 0., error, capacity, z_bounds=mass["center_z_bounds_mm"])
    # At zero normal reaction the minimum vertical moment arm balances
    # the acceleration moment. Increasing vacuum cannot change that arm.
    ax, _, az = (v/1000 for v in accel)
    if az < 9.81 and mass["center_z_bounds_mm"][1] <= 0:
        arm = abs(mass["center_mm"][0])+mass["center_error_mm"][0]+error
        h = case["height_max_mm"]
        case["exclusive_min_pitch_mm"] = 2*(arm+h*ax/(9.81-az))
        if h > 0 and pitch/2 > arm:
            case["exclusive_axial_accel_mm_s2"] = 1000*(pitch/2-arm)*(9.81-az)/h
        if ax > 0 and pitch/2 > arm:
            case["exclusive_max_depth_mm"] = (pitch/2-arm)*(9.81-az)/ax
    return case


def pressure_screen(option, cases, outer_radius):
    diameter = option.effective_diameter_mm
    area = math.pi*((diameter/2) if diameter else outer_radius)**2
    # 1 kPa applied to 1 mm² gives 0.001 N. If only the outside
    # radius is known, the computed pressure is an optimistic lower bound.
    issues = []
    if not diameter:
        issues.append("unknown_effective_area")
    cap = option.capacity
    if not cap:
        issues.append("missing_joint_capacity")
    elif cap.normal_N > area*cap.vacuum_required_kpa/1000+1e-9:
        issues.append("rating_above_ideal_normal_force")
    elif cap.evidence == "trial":
        issues.append("trial_joint_capacity")
    if any(len(c["cups"]) != 2 for c in cases.values()):
        return dict(issues=issues+["outside_translation_model"], required_kpa=None, loss=None)
    peaks = []
    for i in range(2):
        name = max(cases, key=lambda k: cases[k]["cups"][i]["normal_upper_N"])
        force = cases[name]["cups"][i]["normal_upper_N"]
        peaks.append(dict(case=name, normal_N=force, pressure_kpa=1000*force/area))
    required = [max(v["pressure_kpa"], cap.vacuum_required_kpa if cap else 0.) for v in peaks]
    margins = [a-b for a, b in zip(option.minimum_kpa, required, strict=True)]
    if min(margins) <= 1e-9:
        issues.append("running_pressure_shortfall")
    if any(c["issues"] for c in cases.values()):
        issues.append("load_or_contact_limit")
    loss = option.loss
    hold = None
    if not loss:
        issues.append("missing_loss_history")
    else:
        through = 0.
        horizon = loss.required_ms
        failed = None
        for interval in loss.intervals:
            if through >= horizon:
                break
            weak = [i for i in range(2) if interval.minimum_kpa[i]-required[i] <= 1e-9]
            if weak:
                failed = dict(start_ms=through, end_ms=interval.end_ms, cups=weak)
                break
            through = interval.end_ms
        if failed:
            issues.append("loss_pressure_shortfall")
        elif through < horizon:
            issues.append("loss_history_too_short")
        if loss.evidence == "trial":
            issues.append("trial_loss_history")
        hold = dict(required_ms=horizon, pressure_covered_through_ms=through,
                    first_unsupported_interval=failed, retention_verified=False)
    return dict(issues=issues, peaks=peaks, required_kpa=required, running_margin_kpa=margins,
                area_mm2=area, outer_area_only=diameter is None, loss=hold)

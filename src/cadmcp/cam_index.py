"""Screen a continuously driven cam with one index per input revolution."""
import math
from fractions import Fraction
from typing import Literal

from pydantic import Field, model_validator

from .index_cycle import OutputEnvelope, _demand, _failures
from .ir.common import Strict
from .joint_loads import _cross, _sub, _unit_vector
from .stepped_joint import _dot
from .joint_preload import Nonnegative, Positive, Source
from .rotary_drive import RotaryDrive, plan_rotary_drive


class CamSpeed(Strict):
    code: Source
    low_rpm: Positive
    high_rpm: Positive

    @model_validator(mode="after")
    def ordered(self):
        if self.low_rpm > self.high_rpm:
            raise ValueError("cam input speed interval is reversed")
        return self


class StationPattern(Strict):
    """One identical, rigidly indexed carrier per station, in declared travel order."""
    instances: list[Source] = Field(min_length=2, max_length=2000)
    direction: int = Field(strict=True, ge=-1, le=1)
    position_tolerance_mm: Positive
    orientation_tolerance_rad: float = Field(strict=True, gt=0, lt=math.pi)

    @model_validator(mode="after")
    def unique(self):
        if not self.direction or len(set(self.instances)) != len(self.instances):
            raise ValueError("expected signed travel and distinct station instances")
        return self


def _pattern_review(load, pattern):
    parts = {p.instance: p for p in load.parts}
    axis = _unit_vector(load.axis)
    first = parts[pattern.instances[0]]
    base = first.assembly_from_part_mm
    arm = _sub([r[3] for r in base[:3]], load.origin_mm)
    radius = math.hypot(*_cross(axis, arm))
    pitch = pattern.direction * math.tau / len(pattern.instances)
    issues = []
    if radius * math.sin(abs(pitch)/2) <= pattern.position_tolerance_mm:
        issues.append("indistinguishable_station_origins")
    rows = []
    for index, name in enumerate(pattern.instances):
        part = parts[name]
        angle = index * pitch
        c, s = math.cos(angle), math.sin(angle)

        def rotate(v):
            cross = _cross(axis, v)
            axial = _dot(axis, v) * (1-c)
            return [c*v[i] + s*cross[i] + axial*axis[i] for i in range(3)]

        pose = part.assembly_from_part_mm
        actual = _sub([r[3] for r in pose[:3]], load.origin_mm)
        distance = math.dist(rotate(arm), actual)
        # Frobenius distance between rotations = 2 sqrt(2) sin(error/2).
        diff = math.hypot(*(math.dist(rotate(u), v) for u, v in
                            zip(list(zip(*base[:3]))[:3], list(zip(*pose[:3]))[:3], strict=True)))
        error = 2*math.asin(min(1., diff / math.sqrt(8)))
        failures = []
        if (part.referenced_sha256, part.configuration) != (first.referenced_sha256, first.configuration):
            failures.append("different_carrier")
        if distance > pattern.position_tolerance_mm:
            failures.append("position")
        if error > pattern.orientation_tolerance_rad:
            failures.append("orientation")
        rows.append(dict(instance=name, angle_rad=angle, position_error_mm=distance,
                         orientation_error_rad=error, failures=failures))
    return dict(radius_mm=radius, pitch_rad=pitch, issues=issues, rows=rows,
                passed=not issues and not any(r["failures"] for r in rows))


class CamIndex(Strict):
    pattern: StationPattern | None = None
    basis: Source
    evidence: Literal["trial", "documented"]
    identity_issues: list[Source] = Field(default_factory=list, max_length=32)
    mode: Literal["continuous_one_index_per_rev", "unknown", "other"] = "unknown"
    stations: int | None = Field(None, strict=True, ge=2, le=10000)
    drive_angle_deg: float | None = Field(None, strict=True, ge=1e-6, lt=360)
    law: Literal["cycloidal", "unknown", "other"] = "unknown"
    speeds: list[CamSpeed] = Field(default_factory=list, max_length=256)
    max_cycle_ms: Positive | None = None
    minimum_dwell_ms: Nonnegative | None = None
    load: RotaryDrive | None = None
    additional_inertia_kg_m2: Nonnegative | None = None
    other_abs_Nm: Nonnegative | None = None
    output: OutputEnvelope | None = None

    @model_validator(mode="after")
    def scope(self):
        if self.pattern:
            if (not self.load or len(self.pattern.instances) != self.stations
                    or set(self.pattern.instances) - set(self.load.moving_instances)):
                raise ValueError("station order must identify one moving carrier per station")
        if self.load and self.load.states:
            raise ValueError("cam model needs empty discrete states")
        if len({s.code.strip().casefold() for s in self.speeds}) != len(self.speeds):
            raise ValueError("duplicate input speed code")
        return self


def plan_cam_index(req: CamIndex) -> dict:
    pending = []
    if req.mode != "continuous_one_index_per_rev":
        pending.append("continuous_one_index_per_rev")
    if req.drive_angle_deg is None:
        pending.append("drive_angle_deg")
    if not req.speeds:
        pending.append("cam_input_speeds")
    timing_ready = not pending
    if req.law != "cycloidal":
        pending.append("cycloidal_law")
    for field in ("stations", "load", "additional_inertia_kg_m2", "other_abs_Nm"):
        if getattr(req, field) is None:
            pending.append(field)
    demand_ready = not pending
    for field in ("max_cycle_ms", "minimum_dwell_ms", "output"):
        if getattr(req, field) is None:
            pending.append(field)
    if req.identity_issues:
        pending.append("identity_review")

    rows = []
    result = dict(basis=req.basis, evidence=req.evidence, production_release=False, pending=pending,
                  inputs=req.model_dump(mode="json", exclude={"load"}), speeds=rows,
                  status="incomplete", feasible_codes=[])
    if req.load:
        load = plan_rotary_drive(req.load)
        result.update(load_basis=req.load.basis, inertia_kg_m2=load["inertia_kg_m2"],
                      gravity_amplitude_Nm=load["gravity_amplitude_Nm"])
    if req.pattern:
        result["pattern"] = _pattern_review(req.load, req.pattern)
        if not result["pattern"]["passed"]:
            pending.append("station_pattern")
    if not timing_ready:
        return result

    fraction = Fraction(str(req.drive_angle_deg)) / 360
    for speed in req.speeds:
        # Each endpoint is a separate constant speed, not a variable-speed cam profile.
        fast = 60000 / Fraction(str(speed.high_rpm))
        slow = 60000 / Fraction(str(speed.low_rpm))
        dwell = fast * (1 - fraction)
        failures = []
        if req.max_cycle_ms is not None and slow > Fraction(str(req.max_cycle_ms)):
            failures.append("max_cycle_ms")
        if req.minimum_dwell_ms is not None and dwell < Fraction(str(req.minimum_dwell_ms)):
            failures.append("minimum_dwell_ms")
        row = dict(code=speed.code, cycle_ms=[float(fast), float(slow)],
                   move_ms=[float(t*fraction) for t in (fast, slow)],
                   dwell_ms=[float(t*(1-fraction)) for t in (fast, slow)],
                   failures=failures, fast_demand=None)
        rows.append(row)
        if demand_ready:
            # At fixed angle fraction, demand bounds are largest at the high speed endpoint.
            row["fast_demand"] = _demand(math.tau / req.stations, float(fast),
                                          load["inertia_kg_m2"][1] + req.additional_inertia_kg_m2,
                                          load["gravity_amplitude_Nm"] + req.other_abs_Nm,
                                          float(fast * fraction))
            if req.output:
                failures.extend(_failures(req.output, row["fast_demand"]))
        if not failures and not pending:
            result["feasible_codes"].append(speed.code)
    if not pending:
        result["status"] = "review_only" if result["feasible_codes"] else "conflict"
    return result

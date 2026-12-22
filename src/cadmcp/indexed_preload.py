"""Conditional clamp and slip screening for a rigid, equal-stiffness two-hole row."""
import math
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .joint_loads import PointForce, Scalar, _cross, _scale, _sum
from .joint_preload import Positive, PreloadLimits, preload_window


class RowForce(PointForce):
    frame: Literal["device", "station"] = Field(description="仅力的方向所属坐标系，作用点始终随阀体转动")


class IndexedCase(_Input):
    station: Label
    name: Label
    factor: float = Field(strict=True, ge=1., le=1e4)
    forces: list[RowForce] = Field(max_length=64, description="座面两孔中点为原点，X 沿孔1至孔2，Z 朝板侧")
    couple_Nmm: list[Scalar] = Field(min_length=3, max_length=3, description="随阀体转动的附加力偶，不重复计入力的力矩")

    @model_validator(mode="after")
    def loaded(self):
        if not any(self.couple_Nmm) and not any(any(f.force_N) for f in self.forces):
            raise ValueError("expected a nonzero load or couple")
        return self


class IndexedProcess(PreloadLimits):
    option: Label
    washer: Label = Field(description="平垫代号，原样本填 STEP")
    nut: Label = Field(description="螺母代号，原样本填 STEP")
    locking: Literal["unknown", "adhesive", "extra_washer", "unchanged_stack"]
    plate_end_MPa: Positive = Field(description="板侧头部或螺母与平垫间许用平均压强")
    device_end_MPa: Positive = Field(description="阀外侧头部或螺母与阀体间许用平均压强")
    washer_plate_MPa: Positive = Field(description="平垫与开槽板间许用平均压强")
    device_plate_MPa: Positive = Field(description="阀体与开槽板接合面许用平均压强")


class IndexedLoading(_Input):
    basis: Label = Field(description="载荷、系数、工况及项目对调整和防松的要求来源")
    evidence: Literal["trial", "documented"]
    adhesive_allowed: bool | None = Field(description="本项目此处能否使用螺纹胶，未知填 null")
    residual_min_N: Positive
    cases: list[IndexedCase] = Field(min_length=1, max_length=48)
    processes: list[IndexedProcess] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def unique(self):
        if len({(c.station, c.name.casefold()) for c in self.cases}) != len(self.cases):
            raise ValueError("duplicate station load case")
        if len({p.name.strip().casefold() for p in self.processes}) != len(self.processes):
            raise ValueError("duplicate installation process")
        return self


def _bounds(coeffs, half):
    """Range of a + b cos(t) + c sin(t), including internal extrema."""
    a, b, c = coeffs
    angle = math.atan2(c, b)
    candidates = [-half, half]
    for i in range(-2, 3):
        t = angle+i*math.pi
        if -half <= t <= half:
            candidates.append(t)
    values = [math.fsum((a, b*math.cos(t), c*math.sin(t))) for t in candidates]
    return min(values), max(values)


def _coefficients(case):
    # Station-fixed force transformed into the rotating row frame by Rz(-t).
    groups = [[], [], []]
    for item in case.forces:
        x, y, z = item.force_N
        terms = [item.force_N] if item.frame == "device" else [(0., 0., z), (x, y, 0.), (y, -x, 0.)]
        for group, force in zip(groups, terms):
            group.append((force, _cross(item.at_mm, force)))
    groups[0].append(((0., 0., 0.), case.couple_Nmm))
    return [(_scale(_sum([f for f, _ in group]), case.factor),
             _scale(_sum([m for _, m in group]), case.factor)) for group in groups]


def resolve_case(case, pitch, half_angle_deg):
    """Signed loads applied to the pair; positive opening points away from the plate."""
    half = math.radians(half_angle_deg)
    terms = _coefficients(case)
    roll = _bounds([m[0] for _, m in terms], half)
    sites = []
    for sign in (-1, 1):
        # The moment around X cannot be equilibrated by two forces on X.
        opening = _bounds([-f[2]/2+sign*m[1]/pitch for f, m in terms], half)
        sx = _bounds([f[0]/2 for f, _ in terms], half)
        sy = _bounds([f[1]/2+sign*m[2]/pitch for f, m in terms], half)
        # Component maxima need not occur at the same angle.
        sites.append(dict(opening_N=max(0., opening[1]), closing_N=max(0., -opening[0]),
                          transverse_N=math.hypot(max(map(abs, sx)), max(map(abs, sy))),
                          signed_opening_N=opening, shear_x_N=sx, shear_y_N=sy))
    return dict(station=case.station, case=case.name, factor=case.factor, sites=sites,
                row_moment_Nmm=roll, missing_support=max(map(abs, roll)) > 1e-7)


@dataclass(frozen=True)
class _Load:
    # A single site may be completely unloaded under a nonzero applied wrench.
    case: str
    opening_N: float
    transverse_N: float


def _screen_site(p, loading, cases, i, row, support):
    limits = dict(plate_end=p.plate_end_MPa*row["sides"]["plate"]["bearing_area_lower_mm2"],
                  device_end=p.device_end_MPa*row["sides"]["valve"]["bearing_area_lower_mm2"],
                  washer_plate=p.washer_plate_MPa*support["supported_area_lower_mm2"])
    loads = [_Load(str(n), c["sites"][i]["opening_N"], c["sites"][i]["transverse_N"])
             for n, c in enumerate(cases)]
    check = preload_window(p, loads, loading.residual_min_N, row["usable_nut_thread_mm"], extra_limits_N=limits)
    # A closing load can increase contact pressure; do not credit it towards slip resistance.
    contact = p.device_plate_MPa*support["device_area_lower_mm2"]
    high = check["allowed_max_N"]
    for n, (case, result) in enumerate(zip(cases, check["cases"], strict=True)):
        result.update(case=case["case"], station=case["station"], case_index=n)
        closing = case["sites"][i]["closing_N"]
        remaining = result["remaining_N"]
        result["friction_required"] = loads[n].transverse_N/remaining if remaining > 0 else None
        high = min(high, contact-p.gain_max_N-closing)
        margin = contact-p.installed_max_N-p.gain_max_N-closing
        result["margins_N"]["device_plate"] = margin
        if margin < 0:
            result["failures"].append("device_plate")
    check.update(slot=i+1, bearing_limits_N=dict(limits, device_plate=contact), allowed_max_N=high,
                 reserve_N=min(check["reserve_N"], high-p.installed_max_N))
    if high < check["required_min_N"] and "empty_preload_window" not in check["failures"]:
        check["failures"].append("empty_preload_window")
    check["feasible"] = not check["failures"] and all(not c["failures"] for c in check["cases"])
    return check


def screen_indexed_loads(layout, loading, resolve_option):
    if {c.station for c in loading.cases} != set(layout.fastening.rooms):
        raise ValueError("load cases must cover exactly the mounting stations")
    pitch = layout.mount.hole_pitch_mm
    cases = [resolve_case(c, pitch, layout.half_angle_deg) for c in loading.cases]
    results = {}
    for p in loading.processes:
        row, tracks, geometry_issues = resolve_option(p)
        item = results[p.name] = dict(geometry_issues=geometry_issues, issues=[], sites=[], window_N=None)
        issues = item["issues"]
        if geometry_issues:
            issues.append("geometry")
        if any(c["missing_support"] for c in cases):
            issues.append("unresolved_row_moment")
        if p.locking == "extra_washer":
            issues.append("rebuild_stack")
        if p.locking == "adhesive" and loading.adhesive_allowed is not True:
            issues.append("adhesive_prohibited" if loading.adhesive_allowed is False else "adhesive_unconfirmed")
        if p.locking == "unknown" or p.retention_status != "supported":
            issues.append("retention_failed" if p.retention_status == "failed" else "retention_unverified")
        if not geometry_issues and row["usable_nut_thread_mm"] < p.required_overlap_mm:
            issues.append("thread_rating_not_applicable")
        if geometry_issues or any(k in issues for k in ("unresolved_row_moment", "rebuild_stack",
                                                       "thread_rating_not_applicable")):
            continue
        sites = [_screen_site(p, loading, cases, i, row, tr) for i, tr in enumerate(tracks)]
        low = max(s["required_min_N"] for s in sites)
        high = min(s["allowed_max_N"] for s in sites)
        item.update(sites=sites, reserve_N=min(s["reserve_N"] for s in sites),
                    min_limit_N=low, max_limit_N=high,
                    lower_slots=[s["slot"] for s in sites if s["required_min_N"] == low],
                    upper_slots=[s["slot"] for s in sites if s["allowed_max_N"] == high])
        if low > high:
            issues.append("no_common_window")
        else:
            item["window_N"] = [low, high]
        if not all(s["feasible"] for s in sites):
            issues.append("process_limits")
    return dict(status="hold", inputs=loading.model_dump(), cases=cases, processes=results,
                half_angle_deg=layout.half_angle_deg, pitch_mm=pitch,
                pending=["applied_loads", "equal_stiffness_and_prying", "effective_contact_and_washer_bending",
                         "tightening_scatter", "fatigue_and_locking", "physical_validation"],
                production_release=False, purchase_authorized=False, motion_authorized=False)

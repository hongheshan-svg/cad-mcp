"""Radial envelope of screws fixed to the tapped member of a counterbored joint."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class ThroughMount(Strict):
    basis: Label = Field(description="图纸螺纹、螺钉包络、误差及允许试移的依据")
    expected_count: int = Field(strict=True, ge=1, le=32)
    clearance_mm: Length
    recess_mm: Length
    pilot_mm: Length
    shank_mm: Length = Field(description="穿过基板的螺纹、杆及根部最大包络直径")
    head_mm: Length = Field(description="螺钉头最大外径")
    radial_loss_mm: Allowance = Field(description="孔径、位置和同轴度等尚未计入的合计单边损失")
    shift_axis: tuple[Position, Position, Position] = Field(description="基板坐标系内的试移单位方向，须垂直于孔轴")
    trial_shift_mm: Position = Field(description="从所给姿态沿试移方向的增量，仅反求横向调节范围")

    @model_validator(mode="after")
    def check(self):
        if not self.pilot_mm < self.shank_mm < self.head_mm or not self.clearance_mm < self.recess_mm:
            raise ValueError("check pilot, shank, head and stepped bore diameters")
        if abs(math.hypot(*self.shift_axis)-1) > 1e-10:
            raise ValueError("shift_axis must be a unit vector")
        return self


def _interval(points, radius):
    """Intersect open chords along coordinate 1 for fixed offsets along coordinate 2."""
    if radius <= 0:
        return None
    low, high = -math.inf, math.inf
    for along, across in points:
        if abs(across) >= radius:
            return None
        half = math.sqrt((radius-abs(across))*(radius+abs(across)))
        low, high = max(low, -along-half), min(high, -along+half)
    return [low, high] if low < high else None


def check_offsets(req, sites, normal, *, eps):
    """All screws share one translation. Never center or move individual holes."""
    if len(sites) != req.expected_count:
        raise ValueError("incomplete fastener group")
    axis = req.shift_axis
    if abs(math.sumprod(axis, normal)) > 1e-10:
        raise ValueError("shift_axis must be perpendicular to the mounting holes")
    side = [normal[i-2]*axis[i-1]-normal[i-1]*axis[i-2] for i in range(3)]
    failures, points = set(), []
    limit = math.inf
    for site in sites:
        delta = [a-b for a, b in zip(site["tap_entry_mm"], site["clearance_exit_mm"], strict=True)]
        along, across = math.sumprod(delta, axis), math.sumprod(delta, side)
        offset = math.hypot(along, across)
        points.append((along, across))
        gaps = {}
        for name, bore, screw in (("shank", "clearance_mm", req.shank_mm), ("head", "recess_mm", req.head_mm)):
            radial = (site[bore]-screw)/2
            limit = min(limit, radial-req.radial_loss_mm)
            margin = radial-req.radial_loss_mm-offset
            if margin <= eps:
                failures.add(f"neighbor_{name}_clearance")
            gaps[name] = dict(radial_mm=radial, nominal_margin_mm=radial-offset, margin_mm=margin)
        site.update(offset_mm=offset, delta_mm=delta, along_mm=along, transverse_mm=across, **gaps)
    # Reserve numerical tolerance before accepting the interior of either interval.
    radius = limit-eps
    travel = _interval(points, radius)
    trial = req.trial_shift_mm
    cross = _interval([(y, x+trial) for x, y in points], radius)
    correction = None
    if cross:
        midpoint = math.fsum(cross)/2
        correction = dict(transverse_mm=midpoint,
                          translation_mm=[trial*x+midpoint*y for x, y in zip(axis, side)],
                          min_margin_mm=limit-max(math.hypot(x+trial, y+midpoint) for x, y in points))
    return dict(scope="fixed_parallel_axes_radial_envelopes_only", sites=sites,
                inward=normal, shift_axis=axis, transverse_axis=side, radial_limit_mm=limit,
                numerical_reserve_mm=eps, shift_open_interval_mm=travel,
                trial_shift_mm=trial, transverse_open_interval_mm=cross, midpoint_trial=correction,
                failures=sorted(failures), repositioned=False, thread_verified=False,
                motion_authorized=False, production_release=False)

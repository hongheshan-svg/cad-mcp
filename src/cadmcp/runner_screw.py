"""Direct seating with a common blind tapped interface at four translated holes."""
from dataclasses import replace
from fractions import Fraction

from pydantic import BaseModel, ConfigDict, Field

from .blind_screw import blind_screw
from .nominal_mounting import _span, _stock
from .slot_layout import Allowance, Length


class RunnerScrew(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")
    basis: str = Field(pattern=r"\S")
    shank_max_mm: Length
    bearing_min_mm: Length
    head_height_max_mm: Length
    through_diameter_bound_mm: Allowance
    seat_depth_bound_mm: Allowance
    min_bearing_overlap_mm: Length
    min_head_cover_mm: Allowance
    length_mm: Length
    length_error_mm: Allowance
    grip_error_mm: Allowance
    thread_depth_mm: Length
    thread_depth_error_mm: Allowance
    pilot_depth_mm: Length
    pilot_depth_error_mm: Allowance
    min_projection_mm: Length
    min_thread_margin_mm: Allowance


def _mm(v):
    return Fraction(str(v))


def screen_runner_screw(part, seats, shift, max_diameter, options, position_bound):
    screw = options.screw
    if screw.bearing_min_mm > options.head_max_mm or screw.bearing_min_mm <= screw.shank_max_mm:
        raise ValueError("expected a bearing diameter between shank and maximum head diameters")
    through = _mm(seats.drill)
    through_bound = _mm(screw.through_diameter_bound_mm)
    depth_bound = _mm(screw.seat_depth_bound_mm)
    if (through_bound >= through or depth_bound >= _mm(seats.cbore[1])
            or depth_bound > _mm(screw.grip_error_mm)):
        raise ValueError("invalid bore limits or grip error excludes the seat depth error")
    for tolerance, bound in ((seats.diameter_tolerance, through_bound),
                             (seats.counterbore_depth_tolerance, depth_bound)):
        if tolerance and max(abs(_mm(v)) for v in tolerance) > bound:
            raise ValueError("screening bounds understate drawing deviations")
    offset = _mm(options.eccentricity_mm)
    radial = (through-through_bound-_mm(screw.shank_max_mm))/2-offset
    overlap = (_mm(screw.bearing_min_mm)-through-through_bound)/2-offset
    cover = _mm(seats.cbore[1])-depth_bound-_mm(screw.head_height_max_mm)
    failures = []
    if radial < _mm(options.min_radial_gap_mm):
        failures.append("shank_gap")
    if overlap < _mm(screw.min_bearing_overlap_mm):
        failures.append("bearing_overlap")
    if cover < _mm(screw.min_head_cover_mm):
        failures.append("head_cover")
    stock = _stock(part) if part.base_type == "extrude" else None
    grips = []
    for inst in seats.instances:
        x, y, z = inst.xyz
        moved = replace(inst, xyz=(x, y-float(shift), z))
        span = _span(stock, moved, float(through+through_bound)/2) if stock else None
        # Enclose the extreme square of planar position errors in a disk.
        radius = float(max_diameter)/2 + float(position_bound) * 2**.5
        support = _span(stock, moved, radius) if stock else None
        if span is None or support is None or span != support:
            failures.append("unverified_grip")
            break
        grips.append(_mm(span)-_mm(seats.cbore[1]))
    axial = None
    if len(grips) == len(seats.instances):
        if len(set(grips)) != 1 or grips[0] <= _mm(screw.grip_error_mm):
            failures.append("inconsistent_grip")
        else:
            params = dict(grip_mm=float(grips[0]), min_projection_mm=screw.min_projection_mm,
                          min_thread_margin_mm=screw.min_thread_margin_mm)
            for name in ("length", "thread_depth", "pilot_depth", "grip"):
                if name != "grip":
                    params[name+"_mm"] = getattr(screw, name+"_mm")
                error = getattr(screw, name+"_error_mm")
                params[name+"_lower_mm"], params[name+"_upper_mm"] = -error, error
            axial = blind_screw(params)
            failures.extend(axial["failures"])
    return dict(shank_gap_mm=float(radial), bearing_overlap_mm=float(overlap), head_cover_mm=float(cover),
                grips_mm=list(map(float, grips)), axial=axial, failures=failures, production_release=False)

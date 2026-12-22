"""Independent worst cases for a round, conical drill and a parallel exit plane."""
import math
from decimal import ROUND_CEILING, ROUND_FLOOR

from pydantic import Field, model_validator

from .ir.common import Strict
from .ir.resolve import resolve_part
from .opposed_trial import OpposedTrial, compare_taps
from .side_tap_trial import SideTapTrial, propose_side_tap
from .tap_process import TapProcess
from .slot_layout import Allowance, Length, _d


class OpposedTap(Strict):
    group: str = Field(min_length=1, max_length=256)
    increment_mm: Length = Field(ge=1e-6, description="两侧直段名义深度的共同设定步距，从零起算")
    cutter_mm: tuple[Length, Length]
    included_angle_deg: tuple[Length, Length]
    depth_error_mm: Allowance
    thread_error_mm: Allowance | None = None
    tap_process: TapProcess | None = None
    min_tap_reserve_mm: Allowance | None = None


class PointFeed(Strict):
    increment_mm: Length = Field(ge=1e-6, description="从进刀面零点起算的钻尖位置步距")
    tip_error_mm: Allowance = Field(description="实际钻尖位置相对设定值的双向最大误差")
    back_clearance_mm: Length = Field(description="背面到最近障碍的保证最小距离")
    min_gap_mm: Length = Field(description="要求钻尖与该障碍保留的最小净距")


class DrillLimits(Strict):
    basis: str = Field(min_length=1, max_length=512)
    stock_mm: tuple[Length, Length]
    cutter_mm: tuple[Length, Length]
    included_angle_deg: tuple[Length, Length]
    depth_error_mm: Allowance
    thread_error_mm: Allowance | None = None
    tap_process: TapProcess | None = None
    min_tap_reserve_mm: Allowance | None = None
    min_wall_mm: Allowance | None = None
    side_trial: SideTapTrial | None = None
    opposed: OpposedTap | None = None
    opposed_trial: OpposedTrial | None = None
    exit_diameter_mm: tuple[Allowance, Length] | None = None
    point_feed: PointFeed | None = None

    @model_validator(mode="after")
    def intervals(self):
        if self.point_feed and (not self.exit_diameter_mm or self.exit_diameter_mm[0] <= 0
                                or self.opposed or self.side_trial):
            raise ValueError("point feed requires positive exit limits and a single group")
        if self.opposed_trial and not self.opposed:
            raise ValueError("tool comparison requires opposed limits")
        if self.opposed and (self.side_trial or self.exit_diameter_mm or not self.min_wall_mm):
            raise ValueError("opposed taps need a positive minimum web without exit or side trial")
        for pair in (self.stock_mm, self.cutter_mm, self.included_angle_deg, self.exit_diameter_mm):
            if pair and pair[0] > pair[1]:
                raise ValueError("unordered drill limits")
        if not self.basis.strip() or not 1 <= self.included_angle_deg[0] <= self.included_angle_deg[1] <= 179:
            raise ValueError("provide a basis and included angles from 1 to 179 degrees")
        return self


def _band(nominal, deviations, error):
    low, high = deviations or (0, 0)
    return (_d(nominal) + min(_d(low), -_d(error)), _d(nominal) + max(_d(high), _d(error)))


def screen_drill_limits(part, group, request):
    resolved = resolve_part(part)
    if request.opposed:
        return _opposed(part, resolved, group, request)
    return _screen_one(part, next((h for h in resolved.holes if h.name == group), None), request)


def _pair_window(holes, setups, sides):
    step = _d(setups[0].opposed.increment_mm)
    lower, thread_floor = [], []
    continuous = _d(0)
    cap = _d(setups[0].stock_mm[0]) - _d(setups[0].min_wall_mm)
    for h, r, side in zip(holes, setups, sides, strict=True):
        low, high = _band(0, h.pilot_depth_tolerance, r.depth_error_mm)
        required = r.tap_process.required(r.min_tap_reserve_mm)
        _, thread_max = _band(h.thread_depth, h.thread_depth_tolerance, r.thread_error_mm or 0.)
        thread_floor.append(thread_max - low)
        minimum = thread_max + required - low
        continuous += minimum
        lower.append((minimum / step).to_integral_value(rounding=ROUND_CEILING) * step)
        tip = r.cutter_mm[1] / (2*math.tan(math.radians(r.included_angle_deg[0]/2)))
        cap -= high + _d(round(tip, 12))
        side.update(required_nominal_depth_mm=float(minimum), worst_tip_length_mm=tip)
    # Both pilots compete for one axial budget. Per-side maxima are conditional
    # on the other side remaining at its rounded minimum.
    upper = (cap / step).to_integral_value(rounding=ROUND_FLOOR) * step
    shared = (cap / (2*step)).to_integral_value(rounding=ROUND_FLOOR) * step
    independent = sum(lower) <= upper
    for i, side in enumerate(sides):
        side["reserve_at_shared_cap_mm"] = float(shared - thread_floor[i])
        side["depth_range_at_peer_min_mm"] = ([float(lower[i]), float(upper-lower[1-i])]
                                              if independent else None)
    return dict(increment_mm=float(step), total_depth_cap_mm=float(cap),
                rounded_minima_mm=list(map(float, lower)), margin_at_minima_mm=float(cap-sum(lower)),
                continuous_margin_mm=float(cap-continuous),
                required_span_at_minima_mm=float(_d(setups[0].stock_mm[0])-cap+sum(lower)),
                independent_feasible=independent, shared_depth_cap_mm=float(shared),
                shared_range_mm=[float(max(lower)), float(shared)] if max(lower) <= shared else None)


def _opposed(part, resolved, group, r):
    from dataclasses import replace
    from .ir.opposed_drills import opposed_drill_pairs

    peer = r.opposed
    names = (group, peer.group)
    by_name = {h.name: h for h in resolved.holes}
    if group == peer.group or any(n not in by_name or by_name[n].type != "tapped" for n in names):
        raise ValueError("two distinct tapped groups required")
    holes = [by_name[n] for n in names]
    wanted = {f"{h.name}[{i.index}]" for h in holes for i in h.instances}
    pairs = opposed_drill_pairs(replace(resolved, holes=holes))
    if not pairs or {v for p in pairs for v in p["target"].split("~")} != wanted:
        raise ValueError("each tap must have an opposed conical pilot with overlapping projection")
    if any(not r.stock_mm[0]-1e-8 <= p["entry_span_mm"] <= r.stock_mm[1]+1e-8 for p in pairs):
        raise ValueError("stock limits must include the local opposed entry spans")
    other = DrillLimits(basis=r.basis, stock_mm=r.stock_mm, min_wall_mm=r.min_wall_mm,
                        **peer.model_dump(exclude={"group", "increment_mm"}))
    setups = [r, other]
    sides = [_screen_one(part, h, setup) for h, setup in zip(holes, setups, strict=True)]
    issues = [s["group"]+"."+key for s in sides for key in s["issues"]]
    pending = [s["group"]+"."+key for s in sides for key in s["pending"]]
    for s, setup in zip(sides, setups, strict=True):
        if setup.tap_process is None:
            pending.append(s["group"]+".tap_process")
    # Assume coaxial worst alignment. Do not credit a nominal lateral offset.
    gap = math.fsum([s["signed_tip_wall_mm"][0] for s in sides] + [-r.stock_mm[0]])
    if gap < r.min_wall_mm-1e-9:
        issues.append("opposed_wall")
    window = None if pending else _pair_window(holes, setups, sides)
    result = dict(groups=list(names), basis=r.basis, nominal_pairs=pairs, sides=sides,
                stock_mm=list(r.stock_mm), min_wall_mm=r.min_wall_mm,
                coaxial_gap_lower_bound_mm=gap, wall_margin_mm=gap-r.min_wall_mm,
                depth_window=window, issues=issues, pending=pending, production_release=False,
                status="conflict" if issues else "incomplete" if pending else "axial_screen_passed")
    if r.opposed_trial:
        result["opposed_trial"] = compare_taps(part, holes, setups, sides)
    return result


def _point_window(h, r, tmin, tmax):
    """Control the apex from the entry face. Cone length and opening share the same angle."""
    feed = r.point_feed
    if (h.type != "simple" or h.drill_point_exit_depth is None or not h.pilot_depth_tolerance
            or not h.diameter_tolerance or h.csink is not None):
        raise ValueError("point feed needs a simple unchamfered point exit with diameter and straight depth limits")
    if not r.stock_mm[0] <= h.drill_point_exit_depth <= r.stock_mm[1]:
        raise ValueError("stock limits must cover nominal exit plane")
    thin, thick = map(_d, r.stock_mm)
    narrow, wide = map(_d, r.cutter_mm)
    step, error = _d(feed.increment_mm), _d(feed.tip_error_mm)
    small, large = map(_d, r.exit_diameter_mm)
    shallow, deep = (_d(h.depth) + _d(d) for d in h.pilot_depth_tolerance)
    bore_min, bore_max = (_d(h.drill) + _d(d) for d in h.diameter_tolerance)
    k_min, k_max = _d(2*tmin), _d(2*tmax)
    short, long = narrow/k_max, wide/k_min
    # For a point-only exit, opening = 2*tan(angle/2)*(actual apex depth - stock).
    # Apply position error once to the intersection of actual-depth constraints.
    lower = dict(straight_depth=shallow+long, exit_diameter=thick+small/k_min)
    upper = dict(straight_depth=deep+short, exit_diameter=thin+large/k_max,
                 back_clearance=thin+_d(feed.back_clearance_mm)-_d(feed.min_gap_mm))
    limit = thin+short  # strictly below this value, even if the allowed exit is wide
    lo = max(lower.values())+error
    hi = min(*upper.values(), limit)-error
    first = (lo/step).to_integral_value(rounding=ROUND_CEILING)*step
    last = (hi/step).to_integral_value(rounding=ROUND_FLOOR)*step
    # Use the same contact tolerance as the forward screen. One step is at least 1e-6 mm.
    contact = limit-_d(1e-9)
    if last+error >= contact:
        last -= step
    issues = []
    if narrow < bore_min or wide > bore_max:
        issues.append("finished_diameter")
    if lo > hi or lo+error >= contact:
        issues.append("no_continuous_setting")
    elif first > last:
        issues.append("no_grid_setting")
    result = dict(issues=issues, increment_mm=float(step), production_release=False,
                  lower_bounds_mm={k: float(v+error) for k, v in lower.items()},
                  upper_bounds_mm={k: float(v-error) for k, v in upper.items()},
                  cylinder_exclusive_upper_mm=float(limit-error), continuous_span_mm=float(hi-lo),
                  range_mm=None, trial=None)
    if issues:
        return result
    result["range_mm"] = [float(first), float(last)]
    # Maximise the lesser axial margin on the admissible grid, preferring the shallow tie.
    centre = (lo+hi)/2
    left = (centre/step).to_integral_value(rounding=ROUND_FLOOR)*step
    setting = min((v for v in (left, left+step) if first <= v <= last), key=lambda v: abs(v-centre))
    exposure_min, exposure_max = setting-error-thick, setting+error-thin
    result["trial"] = dict(tip_depth_mm=float(setting), setting_margin_mm=float(min(setting-lo, hi-setting)),
                           straight_depth_mm=[float(setting-error-long), float(setting+error-short)],
                           exit_diameter_mm=[float(exposure_min*k_min), float(exposure_max*k_max)],
                           protrusion_mm=[float(exposure_min), float(exposure_max)],
                           back_gap_min_mm=float(_d(feed.back_clearance_mm)-exposure_max),
                           cylinder_to_back_min_mm=float(limit-setting-error))
    return result


def _screen_one(part, h, r):
    if not h or h.type not in ("simple", "clearance", "tapped") or h.through or not h.drill_point_depth:
        raise ValueError("expected a blind round drill group with a conical point")
    group = h.name
    piercing = h.drill_point_exit_depth is not None
    if (piercing and r.min_wall_mm is not None) or (not piercing and r.exit_diameter_mm is not None):
        raise ValueError("use exit limits only for specified point breakthrough and wall limits otherwise")
    if h.type != "tapped" and (r.thread_error_mm is not None or r.min_tap_reserve_mm is not None or r.tap_process):
        raise ValueError("tap limits require a tapped group")
    a, b = r.included_angle_deg
    angle = math.degrees(2*math.atan2(h.drill/2, h.drill_point_depth))
    if not (a-1e-8 <= angle <= b+1e-8 and r.cutter_mm[0] <= h.drill <= r.cutter_mm[1]):
        raise ValueError("drill diameter and included angle must include nominal geometry")
    shallow, deep = _band(h.depth, h.pilot_depth_tolerance, r.depth_error_mm)
    if shallow <= 0:
        raise ValueError("pilot depth must remain positive")
    thin, thick = r.stock_mm
    narrow, wide = r.cutter_mm
    tmin, tmax = (1. if v == 90 else math.tan(math.radians(v/2)) for v in (a, b))
    # Exit diameters saturate when the cylindrical wall crosses the back face.
    neck_min, neck_max = thin-float(deep), thick-float(shallow)
    wall = [neck_min-wide/(2*tmin), neck_max-narrow/(2*tmax)]
    opening = [max(0., narrow-2*max(0., neck_max)*tmax), max(0., wide-2*max(0., neck_min)*tmin)]
    issues, pending = [], []
    result = dict(group=group, count=len(h.instances), basis=r.basis, point_breakthrough=piercing,
                  straight_depth_mm=[float(shallow), float(deep)], signed_tip_wall_mm=wall,
                  exit_diameter_mm=opening, production_release=False)
    if r.point_feed:
        result["point_feed"] = _point_window(h, r, tmin, tmax)
        if result["point_feed"]["issues"]:
            issues.append("point_feed")
    if piercing:
        if neck_min <= 1e-9:
            issues.append("cylinder_reaches_exit")
        if wall[1] >= -1e-9:
            issues.append("point_exit_not_guaranteed")
        if r.exit_diameter_mm is None:
            pending.append("exit_diameter_limits")
        elif opening[0] < r.exit_diameter_mm[0]-1e-9 or opening[1] > r.exit_diameter_mm[1]+1e-9:
            issues.append("exit_diameter")
    else:
        if wall[0] <= 1e-9:
            issues.append("tip_reaches_exit")
        if r.min_wall_mm is None:
            pending.append("minimum_wall")
        elif wall[0] < r.min_wall_mm-1e-9:
            issues.append("tip_wall")
    if h.type == "tapped":
        if h.thread_depth is None:
            raise ValueError("explicit thread depth required")
        lo, hi = _band(h.thread_depth, h.thread_depth_tolerance, r.thread_error_mm or 0.)
        if lo <= 0:
            raise ValueError("thread depth must remain positive")
        if r.thread_error_mm is None and h.thread_depth_tolerance is None:
            pending.append("thread_depth_error")
        result["thread_depth_mm"] = [float(lo), float(hi)]
        result["tap_reserve_min_mm"] = float(shallow-hi)
        if shallow < hi:
            issues.append("thread_beyond_pilot")
        reserve = None if r.min_tap_reserve_mm is None else _d(r.min_tap_reserve_mm)
        if r.tap_process:
            reserve = r.tap_process.required(r.min_tap_reserve_mm)
            result["tap_budget"] = r.tap_process.budget(shallow-hi, r.min_tap_reserve_mm)
        if reserve is None:
            pending.append("tap_reserve_requirement")
        elif shallow-hi < reserve:
            issues.append("tap_reserve")
    if r.side_trial:
        if h.type != "tapped":
            raise ValueError("side trial requires a tapped group")
        result["side_trial"] = propose_side_tap(part, h, r, hi, reserve)
    return dict(**result, issues=issues, pending=pending,
                status="conflict" if issues else "incomplete" if pending else "axial_screen_passed")

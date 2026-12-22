"""Conservative mouth crossings for a fixed-attitude tangent departure."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate
from .slot_layout import Allowance

_G = 9810.  # trial acceleration in mm/s²
_EPS = 1e-6


class BinMouth(Strict):
    name: Label
    low_xy_mm: tuple[Coordinate, Coordinate]
    high_xy_mm: tuple[Coordinate, Coordinate]
    z_mm: Coordinate

    @model_validator(mode="after")
    def check(self):
        if any(a >= b for a, b in zip(self.low_xy_mm, self.high_xy_mm)):
            raise ValueError("bin mouth needs positive clear dimensions")
        return self


class DischargeBins(Strict):
    basis: Label
    direct: BinMouth = Field(description="直落箱口在世界坐标的内接净矩形，扣除箱沿与定位偏差")
    diverted: BinMouth = Field(description="分流箱口在世界坐标的内接净矩形，扣除箱沿与定位偏差")
    speed_mm_s: tuple[Allowance, Allowance] = Field(description="假设沿斜面切向离板的速度下界及上界，mm/s")

    @model_validator(mode="after")
    def check(self):
        a, b = self.direct, self.diverted
        if a.name == b.name or all(max(a.low_xy_mm[i], b.low_xy_mm[i]) < min(a.high_xy_mm[i], b.high_xy_mm[i])
                                   for i in range(2)):
            raise ValueError("require separate bin openings in plan")
        if self.speed_mm_s[0] > self.speed_mm_s[1]:
            raise ValueError("reversed exit speed interval")
        return self


def _entry(mouth, rect):
    margins = [[rect[0][i]-mouth.low_xy_mm[i], mouth.high_xy_mm[i]-rect[1][i]] for i in range(2)]
    return dict(name=mouth.name, crossing_xy_mm=rect, side_margins_mm=margins,
                inside=all(min(pair) > _EPS for pair in margins))


def _throw(speed, height, tangent):
    # Positive root, rationalised to avoid cancellation at high speeds.
    horizontal = speed/math.hypot(1., tangent)
    vertical = horizontal*tangent
    return horizontal*2*height/(math.sqrt(vertical**2+2*_G*height)+vertical)


def _speed(distance, height, tangent):
    if distance <= 0:
        return 0.
    residual = height-distance*tangent
    if residual <= 0:
        return None
    return distance*math.hypot(1., tangent)*math.sqrt(_G/(2*residual))


def _required_drop(distance, speed, tangent):
    if distance <= 0:
        return 0.
    if speed == 0:
        return None
    return distance*tangent+.5*_G*(distance*math.hypot(1., tangent)/speed)**2


def bin_trial(q, rect, hit_z, down_z, tray_bottom, outlet, bypass_clear):
    """All distances are along downhill plan direction or signed gravity."""
    direct, target = q.direct, q.diverted
    report = dict(basis=q.basis, speed_mm_s=q.speed_mm_s, gravity_mm_s2=_G,
                  model="fixed_attitude_tangent_no_drag", direct=None, diverted=None,
                  openings_verified=False, entry_verified=False, motion_authorized=False,
                  production_release=False, status="hold", outlet=outlet)
    if bypass_clear and down_z*direct.z_mm > tray_bottom:
        report["direct"] = _entry(direct, rect)
    else:
        report["direct_issue"] = "direct_path_unproven"
    if not outlet.get("corridor_clear"):
        return dict(report, issue="outlet_unproven")

    axis, sign, tangent = outlet["axis"], outlet["sign"], outlet["tangent"]
    low, high = sorted(sign*r[axis] for r in rect)
    near, far = sorted(sign*r[axis] for r in (target.low_xy_mm, target.high_xy_mm))
    lip = sign*outlet["lip_mm"]
    # No known release pivot. Bracket loss of support from first to last
    # footprint edge at the lip, including lateral allowances in both bounds.
    first, last = lip-high, lip-low
    report["departure_run_mm"] = [first, last]
    lowest, highest = max(down_z*z for z in hit_z), min(down_z*z for z in hit_z)
    bottom = max(tray_bottom, lowest+last*tangent)
    mouth = down_z*target.z_mm
    if first < 0 or mouth <= bottom+_EPS:
        return dict(report, issue="departure_or_height_unproven")

    # For fixed speed, run + throw(H-run*tan) is nondecreasing:
    # its derivative is g*time/(vertical_speed + g*time).
    slow, fast = q.speed_mm_s
    h1, h2 = mouth-lowest-first*tangent, mouth-highest-last*tangent
    lo = low+first+_throw(slow, h1, tangent)
    hi = high+last+_throw(fast, h2, tangent)
    crossing = [list(r) for r in rect]
    crossing[0][axis], crossing[1][axis] = sorted([sign*lo, sign*hi])
    check = report["diverted"] = _entry(target, crossing)
    report.update(near_margin_mm=lo-near, far_margin_mm=far-hi,
                  frictionless_from_rest_mm_s=[math.sqrt(2*_G*d*tangent) for d in (first, last)],
                  speed_window_mm_s=None, raise_window_mm=None, downstream_shift_mm=None)
    if min(check["side_margins_mm"][1-axis]) <= _EPS:
        return dict(report, issue="cross_slope_miss")

    # Translate the target downstream only. The other opening can limit
    # the travel if it lies directly in front of the moving opening.
    least_shift, most_shift = max(0., hi-far+_EPS), lo-near-_EPS
    other = 1-axis
    if (direct.low_xy_mm[other] < target.high_xy_mm[other]
            and target.low_xy_mm[other] < direct.high_xy_mm[other]):
        obstacle = min(sign*r[axis] for r in (direct.low_xy_mm, direct.high_xy_mm))
        if obstacle >= far:
            most_shift = min(most_shift, obstacle-far-_EPS)
    if most_shift > least_shift:
        mid = (least_shift+most_shift)/2
        report["downstream_shift_mm"] = dict(open_interval=[least_shift, most_shift],
            trial_xy_mm=[sign*mid if i == axis else 0. for i in range(2)],
            trial_margin_mm=min(lo-near-mid, far+mid-hi, *check["side_margins_mm"][other]),
            frame_clearance_verified=False)

    # Open limits, no authorization at equality. None at the upper end
    # indicates that the tangent asymptote never reaches the far edge.
    needed, limit = near-low-first+_EPS, far-high-last-_EPS
    v_min = _speed(needed, h1, tangent)
    v_max = _speed(limit, h2, tangent)
    if limit > 0 and v_min is not None and (v_max is None or v_max > v_min):
        report["speed_window_mm_s"] = [v_min, v_max]
    # Raise the mouth against gravity. Retain the full product and tray above
    # it and check both sides, including the slow end after raising.
    min_drop = _required_drop(needed, slow, tangent)
    max_drop = _required_drop(limit, fast, tangent)
    if min_drop is not None and limit > 0:
        least = max(0., h2-max_drop) if max_drop is not None else 0.
        most = min(mouth-bottom-_EPS, h1-min_drop)
        if most > least:
            report["raise_window_mm"] = [least, most]
    return report

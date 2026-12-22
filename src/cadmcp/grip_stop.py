"""Invert a bounded per-jaw force/displacement curve after centering.

The workpiece stays supported while the four contacts are established.
Travel, calibration and stopping errors are per side, not summed pair travel.
"""
import math
from fractions import Fraction
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Distance
from .product_family import Allowance


class GripContact(Strict):
    basis: Label
    diameter_mm: Distance
    diameter_error_mm: Allowance = Field(description="直径相对名义值的双向最大偏差，含圆度和温度")
    offset_mm: Allowance = Field(description="夹紧前已完成定心，单轴残余偏心上界")
    face_error_mm: Allowance = Field(description="单侧指面相对名义位置的最大偏差")

    @model_validator(mode="after")
    def radius(self):
        if self.diameter_error_mm >= self.diameter_mm:
            raise ValueError("minimum work diameter must be positive")
        return self


class ForceKnot(Strict):
    compression_mm: Allowance
    low_N: float = Field(strict=True, ge=0, le=1e9, allow_inf_nan=False)
    high_N: float = Field(strict=True, ge=0, le=1e9, allow_inf_nan=False)


class GripStop(Strict):
    basis: Label = Field(description="单指接触后整条传力链的力位移上下包络依据，分段线性界限须覆盖段内、保压与制停")
    evidence: Literal["trial", "bounded"]
    mode: Literal["absolute", "individual_touch"] = Field(
        description="相对张开位的固定停止位置，或各指独立检测接触后分别计量的增量")
    curve: list[ForceKnot] = Field(min_length=2, max_length=128)
    step_mm: Distance
    stop_error_mm: Allowance = Field(description="停止位置双向误差，含回差、重复性和接触后的工件漂移")
    overrun_mm: Allowance = Field(description="发出停止指令后附加内移上界，含延迟、制动及惯性")
    touch_error_mm: Allowance | None = Field(default=None, description="每指独立接触检测的零点误差上界")

    @model_validator(mode="after")
    def valid(self):
        if (self.mode == "individual_touch") != (self.touch_error_mm is not None):
            raise ValueError("only individually sensed contacts require a touch error")
        first = self.curve[0]
        if first.compression_mm or first.low_N or first.high_N:
            raise ValueError("force envelope must start at unloaded touch")
        for a, b in zip(self.curve, self.curve[1:]):
            if (a.compression_mm >= b.compression_mm or a.low_N > b.low_N
                    or a.high_N > b.high_N or b.low_N > b.high_N):
                raise ValueError("expected increasing compression and ordered nondecreasing force bounds")
        return self


def _q(x):
    return Fraction(str(x))


def _up(x):
    return math.ceil(x*10**6)/10**6


def _down(x):
    return math.floor(x*10**6)/10**6


def _at(points, x):
    """Piecewise linear interpolation inside a closed calibration range only."""
    for (a, u), (b, v) in zip(points, points[1:]):
        if a <= x <= b:
            return u+(v-u)*(x-a)/(b-a)
    raise ValueError("outside calibrated compression")


def _inverse(points, value, *, upper):
    # Traverse from the permitted side of a plateau so equality is included.
    order = points[::-1] if upper else points
    if (order[0][1] <= value if upper else order[0][1] >= value):
        return order[0][0]
    for (a, u), (b, v) in zip(order, order[1:]):
        if (v <= value if upper else v >= value):
            return a+(b-a)*(value-u)/(v-u)
    return None


def plan_contact(contact, stop, opening, stroke, loads, imbalance, *, root_limit=None, closing=None):
    """Compute requirements even if the allowable wall force is unknown."""
    nominal = (opening-_q(contact.diameter_mm))/2
    error = _q(contact.diameter_error_mm)/2+_q(contact.offset_mm)+_q(contact.face_error_mm)
    early, late = nominal-error, nominal+error
    minimum = _q(loads["minimum_preload_N"])
    maximum = loads["maximum_preload_N"]
    report = dict(contact_mm=[_down(early), _up(late)], nominal_mm=float(nominal),
                  contact_spread_mm=_up(2*error), usable_after_latest_mm=_down(stroke-late),
                  minimum_preload_N=float(minimum), maximum_preload_N=maximum,
                  status="unresolved", issues=[], missing=[], motion_authorized=False, production_release=False)
    issues, missing = report["issues"], report["missing"]
    if early <= 0:
        issues.append("open_contact")
    if late >= stroke:
        issues.append("no_compression_travel")
    if maximum is None:
        missing.append("wall_limit")
    if not stop:
        missing.append("stop_response")
        return report
    if stop.evidence != "bounded":
        missing.append("bounded_response")
    relative = stop.mode == "individual_touch"
    uncertainty = _q(stop.stop_error_mm)+_q(stop.touch_error_mm or 0)
    overrun, step = _q(stop.overrun_mm), _q(stop.step_mm)
    low = [(_q(k.compression_mm), _q(k.low_N)) for k in stop.curve]
    high = [(_q(k.compression_mm), _q(k.high_N)) for k in stop.curve]
    if closing:
        # The calibrated force interval must also fit the stated actuator
        # envelope, even if the wall and friction alone would allow more.
        minimum = max(minimum, closing[0])
        report["minimum_preload_N"] = _up(minimum)
        report["drive_upper_N"] = _down(closing[1])
    required = _inverse(low, minimum, upper=False)
    report.update(mode=stop.mode, basis=stop.basis, evidence=stop.evidence,
                  compression_spread_mm=_up(2*uncertainty+overrun+(0 if relative else 2*error)))
    if required is None:
        issues.append("insufficient_calibrated_force")
        return report

    # Independent touch cancels the static spread in compression, but
    # never the absolute travel needed by the latest-contacting finger.
    start = required+uncertainty+(0 if relative else late)
    first = math.ceil(start/step)*step
    least = first-uncertainty-(0 if relative else late)
    most = first+uncertainty+overrun-(0 if relative else early)
    end = first+uncertainty+overrun+(late if relative else 0)
    report.update(required_compression_mm=_up(required), earliest_grid_mm=float(first),
                  compression_at_first_mm=[_down(least), _up(most)], travel_at_first_mm=_up(end))
    if end > stroke:
        issues.append("stop_stroke")
    if most > high[-1][0]:
        issues.append("compression_outside_calibration")
    else:
        peak = _at(high, most)+imbalance
        report.update(preload_at_first_N=[_down(_at(low, least)), _up(peak-imbalance)],
                      required_wall_limit_N=_up(peak))
        if root_limit is not None and peak > _q(root_limit):
            issues.append("root_load_budget")
    if maximum is None:
        return report
    cap = min(_q(maximum), closing[1]) if closing else _q(maximum)
    if root_limit is not None:
        cap = min(cap, _q(root_limit)-imbalance)
    report["maximum_preload_N"] = _down(cap)
    allowed = _inverse(high, cap, upper=True)
    if allowed is None or allowed < required:
        issues.append("compression_window")
        return report
    # Restrict the command by both force and physical travel. The maximum
    # compression never extends past the final calibration knot.
    upper = min(allowed+(0 if relative else early), stroke-(late if relative else 0))
    last = math.floor((upper-uncertainty-overrun)/step)*step
    report.update(maximum_compression_mm=_down(allowed),
                  overrun_budget_mm=_down(upper-uncertainty-first))
    if first > last:
        issues.append("no_grid_stop")
    if not issues:
        report.update(status="trial_interval" if missing else "interval_for_review",
                      grid_interval_mm=[float(first), float(last)], grid_count=int((last-first)/step)+1)
    return report

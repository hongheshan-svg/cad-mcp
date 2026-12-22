"""Screen the free projection of two identical vertical cups at a common plate height."""
import math
from decimal import Context, Decimal, localcontext
from fractions import Fraction

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Coordinate, Distance
from .model_payload import Magnitude, Positive


def _q(x):
    return Fraction(str(x))


class CupTravel(Strict):
    basis: Label = Field(description="同一吸盘与缓冲杆组合在整个压缩区间内的约束及静态力包络依据")
    projection_mm: tuple[Distance, Distance] = Field(description="自由唇口到板底的最小和最大伸出量，相等为固定")
    step_mm: Positive = Field(description="从最小伸出量起算的调节步距，固定时不改变位置")
    compression_mm: tuple[Magnitude, Distance]
    preload_N: tuple[Magnitude, Magnitude]
    rate_N_per_mm: tuple[Magnitude, Magnitude] = Field(description="单杯接触力按预载加刚度乘压缩量包络，非吸持力")

    @model_validator(mode="after")
    def ranges(self):
        if any(lo > hi for lo, hi in (self.projection_mm, self.preload_N, self.rate_N_per_mm)):
            raise ValueError("reversed travel or force bounds")
        if self.compression_mm[0] >= self.compression_mm[1]:
            raise ValueError("empty compression range")
        if (_q(self.projection_mm[1])-_q(self.projection_mm[0])) % _q(self.step_mm):
            raise ValueError("both projection limits must be on the same grid")
        return self


class PickupTravel(Strict):
    basis: Label = Field(description="各款使用同一刚性安装基准，工件允许静态接触力及误差依据")
    plate_top_z_mm: Coordinate = Field(description="取件时安装板顶面在工艺系的名义高度")
    z_error_mm: Magnitude = Field(description="单侧综合相对高度误差，涵盖两杯、产品、工装、板厚和执行端")
    min_plate_gap_mm: Distance = Field(description="吸取面与安装板底面最小允许距离")
    min_margin_mm: Magnitude = Field(description="在允许压缩量与静态力约束内再留的单侧压缩余量")
    contact_force_N: tuple[Magnitude, Positive] = Field(description="每款都允许的单杯静态接触力范围")
    max_pair_force_N: Positive
    options: dict[Label, CupTravel] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def forces(self):
        if self.contact_force_N[0] > min(self.contact_force_N[1], self.max_pair_force_N/2):
            raise ValueError("inconsistent force limits for a pair of cups")
        return self


def _inward(q, sign):
    x = float(q)
    return math.nextafter(x, math.copysign(math.inf, sign)) if (_q(x)-q)*sign < 0 else x


def screen_travel(study, option, thickness, surfaces):
    """Find the best adjustment after intersecting force and travel constraints."""
    from .learn.lip_setting import solve_window

    spec = study.options[option]
    bottom = _q(study.plate_top_z_mm)-_q(thickness)
    error = _q(study.z_error_mm)
    gap = bottom-max(_q(z) for z in surfaces.values())-error
    out = dict(plate_bottom_z_mm=float(bottom), minimum_plate_gap_mm=float(gap),
               machine_setting_verified=False, dynamic_contact_verified=False, production_release=False)
    if gap < _q(study.min_plate_gap_mm):
        return dict(out, passed=False, issue="plate_gap")
    low, high = map(_q, spec.compression_mm)
    p, P = map(_q, spec.preload_N)
    k, K = map(_q, spec.rate_N_per_mm)
    minimum = _q(study.contact_force_N[0])
    maximum = min(_q(study.contact_force_N[1]), _q(study.max_pair_force_N)/2)
    if p < minimum:
        if not k:
            return dict(out, passed=False, issue="insufficient_preload")
        low = max(low, (minimum-p)/k)
    if P > maximum:
        return dict(out, passed=False, issue="excess_preload")
    if K:
        high = min(high, (maximum-P)/K)
    if low >= high:
        return dict(out, passed=False, issue="no_force_window")
    effective = [_inward(low, 1), _inward(high, -1)]
    if effective[0] >= effective[1]:
        return dict(out, passed=False, issue="force_resolution")
    short, long = map(_q, spec.projection_mm)
    out["effective_compression_mm"] = effective
    # Preserve the datum when subtracting decimal plate and stem dimensions.
    with localcontext(Context(prec=360)):
        grid = [Decimal(v.numerator)/Decimal(v.denominator) for v in (bottom-long, bottom-short)]
    travel = solve_window({n: [z, z] for n, z in surfaces.items()}, effective, study.z_error_mm,
                          grid, spec.step_mm)
    out.update(travel)
    if not travel["passed"]:
        return out
    # Recompute the selected grid point and endpoint forces independently.
    index = round((bottom-_q(travel["lip_z_mm"])-short)/_q(spec.step_mm))
    projection = short+index*_q(spec.step_mm)
    lip = bottom-projection
    if not short <= projection <= long or float(lip) != travel["lip_z_mm"]:
        return dict(out, passed=False, issue="projection_resolution")
    out.update(projection_mm=float(projection), adjustment_index=index)
    margin = high-low
    for name, z in surfaces.items():
        a, b = _q(z)-lip-error, _q(z)-lip+error
        margin = min(margin, a-low, high-b)
        f, F = p+k*a, P+K*b
        case = travel["cases"][name]
        case.update(contact_force_N=[float(f), float(F)], pair_upper_N=float(2*F))
        if not (low <= a <= b <= high and minimum <= f <= F <= maximum):
            return dict(out, passed=False, issue="compression_recheck")
    out["margin_mm"] = float(margin)
    if margin < _q(study.min_margin_mm):
        return dict(out, passed=False, issue="compression_reserve")
    return out

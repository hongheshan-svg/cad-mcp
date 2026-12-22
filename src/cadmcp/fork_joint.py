"""Open fork and coupler screening at a fixed shaft datum, in millimetres."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position

Vector = tuple[Position, Position, Position]


class JointIdentity(Strict):
    source_sha256: Digest
    order_code: Label
    file_code: Label
    model_codes: list[Label] = Field(min_length=1, max_length=8)
    face_edit: bool | None = Field(None, strict=True, description="是否存在移动面改形，未知不填")

    def review(self):
        issues = []
        if any(code.strip() != self.order_code.strip() for code in (self.file_code, *self.model_codes)):
            issues.append("conflicting_joint_codes")
        if self.face_edit is not False:
            issues.append("joint_face_edit" if self.face_edit else "joint_edits_unknown")
        return dict(scope="declared_identifiers_only", issues=issues, source_sha256=self.source_sha256,
                    configuration_verified=False, purchase_authorized=False)


class ShoulderBand(Strict):
    diameter_mm: Length = Field(description="避碰用外接圆直径上界")
    land_diameter_mm: Length = Field(description="内侧连续平面环带外径下界，不计六角尖部或倒角")
    thickness_mm: Length = Field(description="向窗口外侧量取的轴向厚度上界")


class ForkShoulders(Strict):
    basis: Label = Field(description="两端挡肩、有效面、边缘扣减、搭接要求和脱杆退出行程依据")
    lower: ShoulderBand
    upper: ShoulderBand
    min_patch_per_prong_mm2: Length = Field(description="每端每个叉臂分别要求的最小投影面积")
    edge_loss_mm: Allowance = Field(description="环带两边及槽直边各自扣减的宽度")
    travel_mm: Length = Field(description="接头与驱动杆分离后沿槽口直退的行程")


class ForkJoint(Strict):
    basis: Label = Field(description="固定接头基准、尺寸包络及误差依据，试验假设须注明")
    origin_mm: Vector = Field(description="接头轴上固定基准点，基板坐标系")
    axis: Vector = Field(description="接头轴正向单位矢量")
    opening: Vector = Field(description="半圆槽底指向槽口的单位矢量，垂直于接头轴")
    slot_width_mm: Length
    neck_diameter_mm: Length = Field(description="穿槽颈部外径上界")
    radial_loss_mm: Allowance = Field(description="径向合计单边预留")
    window_mm: tuple[Position, Position] = Field(description="相对接头基准沿轴正向量取的两挡肩内侧坐标")
    axial_loss_mm: Allowance = Field(description="两端分别预留的轴向余量")
    identity: JointIdentity | None = None
    shoulders: ForkShoulders | None = None

    @model_validator(mode="after")
    def validate_frame(self):
        if (any(abs(math.hypot(*d)-1) > 1e-10 for d in (self.axis, self.opening))
                or abs(math.sumprod(self.axis, self.opening)) > 1e-10):
            raise ValueError("fork axis and opening must be perpendicular unit vectors")
        if self.window_mm[0] >= self.window_mm[1]:
            raise ValueError("order the joint window along its positive axis")
        if self.shoulders:
            for end in (self.shoulders.lower, self.shoulders.upper):
                if not self.neck_diameter_mm < end.land_diameter_mm <= end.diameter_mm:
                    raise ValueError("require neck < shoulder land <= outside diameter")
        return self


def _shift_bound(mount, a, b):
    """Outer bound only. Each hole may attain its extreme at a different transverse shift."""
    radius = mount["radial_limit_mm"]-mount["numerical_reserve_mm"]
    if a >= b or radius <= 0:
        return None
    lower, upper = -math.inf, math.inf
    for hole in mount["sites"]:
        x, y = hole["along_mm"], hole["transverse_mm"]
        nearest = max(0., a+y, -b-y)
        if nearest >= radius:
            return None
        reach = math.sqrt((radius-nearest)*(radius+nearest))
        lower = max(lower, -x-reach)
        upper = min(upper, -x+reach)
    return [lower, upper] if lower < upper else None


def axial_fit(q, span, mount, eps):
    """Keep the shaft fixed for mount fitting. Report an independent datum sensitivity."""
    low, high = span
    left = low-q.window_mm[0]-q.axial_loss_mm
    right = q.window_mm[1]-high-q.axial_loss_mm
    start, end = -left+eps, right-eps
    result = dict(fork_span_mm=span, thickness_mm=high-low, end_margins_mm=[left, right],
                  required_window_width_mm=high-low+2*q.axial_loss_mm,
                  axial_shift_open_mm=[start, end] if start < end else None,
                  fits=min(left, right) > eps)
    if start < end:
        # Opposite sign for hypothetical joint movement with the fork held still.
        result["datum_sensitivity"] = dict(joint_shift_open_mm=[-end, -start],
                                           centered_shift_mm=-(start+end)/2,
                                           adjustability_verified=False, requires_recheck=True)
    if mount is None:
        return result
    sign = math.sumprod(mount["transverse_axis"], q.axis)
    if min(math.dist(mount["transverse_axis"], [s*v for v in q.axis]) for s in (-1, 1)) > 1e-9:
        raise ValueError("mount transverse adjustment must align with the fork axis")
    a, b = (start, end) if sign > 0 else (-end, -start)
    screw = mount["transverse_open_interval_mm"]
    coupled = dict(trial_shift_mm=mount["trial_shift_mm"], transverse_open_interval_mm=None,
                   shift_outer_bound_mm=_shift_bound(mount, a, b),
                   fixed_center_width_lower_mm=None,
                   translation_mm=None, requires_recheck=True)
    if screw:
        target = (a+b)/2
        miss = max(0., screw[0]-target, target-screw[1])
        coupled["fixed_center_width_lower_mm"] = high-low+2*(q.axial_loss_mm+miss+eps)
        a, b = max(a, screw[0]), min(b, screw[1])
        if a < b:
            midpoint = (a+b)/2
            coupled.update(transverse_open_interval_mm=[a, b], translation_mm=[
                x*mount["trial_shift_mm"]+y*midpoint for x, y in zip(mount["shift_axis"], mount["transverse_axis"])])
    result["mount_and_window_only"] = coupled
    return result

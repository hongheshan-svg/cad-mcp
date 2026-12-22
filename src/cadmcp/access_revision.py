"""Size a straight tool passage without confusing drive access with fastener extraction."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Length
from .pivot_joint import PivotJoint
from .port_order import FixedPart


class AccessProtection(Strict):
    pilot_mm: Length
    outside_mm: Length
    count: int = Field(strict=True, ge=1, le=512)


class AccessRevision(Strict):
    joint: PivotJoint
    basis: Label = Field(description="原位维护任务、紧固件和工具包络、保护区及加工偏差依据")
    service: Literal["drive", "head_passage"] = Field(description="驱动端进入，或另要求螺钉头能穿过。均不证明能拆下螺钉")
    driver_mm: Length = Field(description="实际工具细端旋转包络直径上界，含接头")
    head_mm: Length = Field(description="螺钉头外径上界")
    reach_mm: Length = Field(description="从主板沉孔底量起的最短细端有效长度")
    barrel_mm: Length = Field(description="工具粗部回转包络最大直径")
    diameter_pm_mm: Length
    axis_error_mm: Length = Field(description="孔位、工具偏心、装配位姿和加工误差折算的单侧上界")
    min_web_mm: Length
    diameters_mm: list[Length] = Field(min_length=1, max_length=24)
    protections: list[AccessProtection] = Field(max_length=16, description="相同底孔的独立保护直径。已检测的同轴附属圆柱面自动叠加取大")
    covers: dict[Label, FixedPart] = Field(max_length=8, description="落座后才装的上方附件，只核维护姿态对直进工具的遮挡")
    part_no: Label
    title: Label
    material: Label
    revision: Label

    @model_validator(mode="after")
    def validate_access(self):
        install = self.joint.installation
        if not install or not install.base_tools or not any(v.access == "in_place" for v in install.base_tools.values()):
            raise ValueError("expected in-place tool sites on a registered pivot installation")
        if self.barrel_mm < self.driver_mm or len(set(self.diameters_mm)) != len(self.diameters_mm):
            raise ValueError("invalid tool barrel or duplicate diameter")
        if min(self.diameters_mm) <= self.diameter_pm_mm or self.part_no == self.joint.part_no:
            raise ValueError("use a positive hole range and a distinct plate identifier")
        if (any(v.outside_mm <= v.pilot_mm for v in self.protections)
                or len({v.pilot_mm for v in self.protections}) != len(self.protections)):
            raise ValueError("invalid bore protection")
        return self


def rotation_bound(radius, relative_walls, required_radius):
    """Upper bound for any clocking, including angles between samples.

    For a continuously varying polar point, its distance to any fixed disk
    changes by at most the arc length. The minimum of these distances has
    the same bound. A negative result is conclusive even at unlimited travel.
    """
    samples = 3600
    best = -math.inf
    for i in range(samples):
        angle = math.tau*i/samples
        x, y = radius*math.cos(angle), radius*math.sin(angle)
        best = max(best, min(math.hypot(x-u, y-v)-r for u, v, r in relative_walls))
    error = math.pi*radius/samples
    upper = best+error+1e-6
    return dict(radius_mm=radius, samples=samples, interpolation_bound_mm=error,
                clearance_radius_upper_mm=upper, required_radius_mm=required_radius,
                excluded_at_all_angles=upper < required_radius, travel_verified=False)


def screen_diameters(q, sites, margin):
    minimum = q.driver_mm if q.service == "drive" else max(q.driver_mm, q.head_mm)
    rows = []
    for diameter in sorted(q.diameters_mm):
        radius = diameter/2
        reserve = q.axis_error_mm+q.diameter_pm_mm/2
        gap = radius-minimum/2-reserve
        web = min(site["obstacle_distance_mm"] for site in sites.values())-radius-reserve
        issues = []
        if gap <= margin+1e-6:
            issues.append("access_clearance")
        if web < q.min_web_mm:
            issues.append("protected_web")
        for a, item in sites.items():
            for b, other in sites.items():
                if a < b and math.dist(item["local_mm"], other["local_mm"])-diameter-2*reserve < q.min_web_mm:
                    issues.append(f"between_holes:{a}/{b}")
        rows.append(dict(diameter_mm=diameter, gap_lower_mm=gap,
                         head_gap_lower_mm=radius-q.head_mm/2-reserve, wall_web_lower_mm=web, issues=issues))
    return rows

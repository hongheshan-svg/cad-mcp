"""Y travel with a rigid return arm. All offsets are from the carriage top centre."""
import math
from decimal import Decimal
from typing import Literal

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .row_moment import Point, Ratings
from .row_payload import _mass
from .slot_layout import Allowance


class ReceiverMoments(Strict):
    basis: Label = Field(description="同一滑台各导程共用的轴向映射、力矩中心、寿命、外伸限值与载荷包络依据")
    reference_mm: Point = Field(description="力矩中心相对滑台安装面中心的 XYZ，行程沿 Y，Z 向上")
    reference_y_error_mm: Allowance = Field(0., description="力矩基准沿 Y 的附加不确定量，双滑块至少覆盖两中心")
    static_nm: Ratings = Field(description="绕全局 X、Y、Z 的静态允许值，N·m")
    dynamic_nm: Ratings = Field(description="绕全局 X、Y、Z 的动态允许值，N·m")
    interaction: Literal["sum_absolute_ratios"]
    span_limit_mm: Ratings = Field(description="从安装面中心分别沿 ±X、±Y、±Z 到最远点的项目筛查上限，含工件")
    error_mm: Allowance = Field(description="各轴力臂与外伸误差，含位置、质心与安装偏差，不得小于工件重心误差")
    lift_acceleration_mm_s2: Allowance = Field(description="整体升降及制停的竖向加速度绝对值上界")
    factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False,
                          description="全载荷放大倍数，至少等于承托惯性放大倍数")
    attachments_upper_kg: Allowance = Field(description="三个连接毛坯之外的附件总质量上限，含紧固件，不含承托和产品")
    attachment_extent_mm: Ratings = Field(description="附件相对安装面中心各轴的绝对坐标上界，含螺钉头")
    drag_n: Allowance = Field(description="沿 Y 附加阻力的绝对值上界")
    drag_at_mm: Point = Field(description="附加阻力作用点相对安装面中心的 XYZ")


def _case(spec, first, gravity, accel_y=0., accel_z=0., *, static=False):
    # Bound each component of r cross F independently. No cancellation.
    x, y, z = first
    drag = [abs(a-b)+spec.error_mm for a, b in zip(spec.drag_at_mm, spec.reference_mm, strict=True)]
    g = gravity+accel_z/1000
    a = accel_y/1000
    raw = [g*y+a*z+spec.drag_n*drag[2], g*x, a*x+spec.drag_n*drag[0]]
    bound = [v*spec.factor/1000 for v in raw]
    limits = spec.static_nm if static else spec.dynamic_nm
    ratios = [v/c for v, c in zip(bound, limits, strict=True)]
    usage = math.fsum(ratios)
    return dict(bound_nm=bound, ratios=ratios, utilization=usage, margin=1-usage, passed=usage <= 1)


def _blank_arm(low, high, ref):
    # Integral mean of |coordinate-ref| for a uniform rectangular blank.
    # Removing stock cannot increase the integral of this nonnegative quantity.
    if low < ref < high:
        return ((ref-low)**2+(high-ref)**2)/(2*(high-low))
    return abs((low+high)/2-ref)


def _term(spec, name, mass, low, high, *, center=None, blank=False):
    arm = []
    for i, ref in enumerate(spec.reference_mm):
        if blank:
            length = _blank_arm(low[i], high[i], ref)
        elif center is not None:
            length = abs(center[i]-ref)
        else:
            length = max(abs(low[i]-ref), abs(high[i]-ref))
        arm.append(length+spec.error_mm+(spec.reference_y_error_mm if i == 1 else 0.))
    return dict(name=name, upper_kg=mass, center_mm=center, bounds_mm=[low, high],
                first_bound_kg_mm=[mass*v for v in arm])


def _station(spec, cycle, gravity, station, product, parts):
    first = [math.fsum(p["first_bound_kg_mm"][i] for p in parts) for i in range(3)]
    cases = dict(hold=_case(spec, first, gravity, static=True),
                 transfer=_case(spec, first, gravity, cycle.acceleration_mm_s2),
                 stop=_case(spec, first, gravity, cycle.stop_acceleration_mm_s2),
                 lift=_case(spec, first, gravity, accel_z=spec.lift_acceleration_mm_s2))
    extremes = []
    for i, axis in enumerate("xyz"):
        extent, name = max((abs(end[i]), p["name"]) for p in parts for end in p["bounds_mm"])
        bound = extent+spec.error_mm
        limit = spec.span_limit_mm[i]
        extremes.append(dict(axis=axis, source=name, nominal_mm=extent, bound_mm=bound,
                             limit_mm=limit, margin_mm=limit-bound))
    issues = ["receiver_moment_"+k for k, v in cases.items() if not v["passed"]]
    issues.extend("receiver_extent_"+e["axis"] for e in extremes if e["margin_mm"] < 0)
    return dict(station=station, product=product, parts=parts, first_bound_kg_mm=first,
                cases=cases, extremes=extremes, issues=issues)


def _attachment_bounds(bridge, layout, ext):
    screws = bridge.post_screws
    if not screws:
        return list(ext)
    radius = screws.head_diameter_mm/2+screws.radial_allowance_mm
    # The top head projects beyond the arm. The lower head is recessed.
    limit = [bridge.post_pitch_mm/2+radius,
             abs(layout["post_y_mm"]-layout["slide_offset_y_mm"])+radius+max(bridge.post_rows),
             layout["tray_bottom_z_mm"]-layout["slide_z_mm"]+screws.head_height_mm+screws.recess_allowance_mm]
    if getattr(bridge, "tray_mount", None):
        tray = bridge.tray_mount.screws
        reach = tray.head_diameter_mm/2+tray.radial_allowance_mm
        limit[0] = max(limit[0], layout["arm_size_mm"][0]/2)
        limit[1] = max(limit[1], abs(layout["slide_offset_y_mm"])+reach)
        limit[2] = max(limit[2], -layout["slide_z_mm"])
    return [max(x, y) for x, y in zip(limit, ext, strict=True)]


def screen_receiver_moments(cfg, layout, trial, rows, load, masses, tray, gravity):
    from .handoff_sweep import _placed
    from .learn.step_pair import _bounds, _volume_center

    bridge, cycle = cfg.bridge, trial.pick.cycle
    spec = bridge.moments
    if bridge.tandem and spec.reference_y_error_mm < bridge.tandem.center_pitch_mm/2+abs(spec.reference_mm[1]):
        raise ValueError("moment origin range must cover both carriage centres")
    if spec.error_mm < cycle.center_error_mm or spec.factor < cycle.factor:
        raise ValueError("receiver moments must cover the support error and load factor")
    if spec.attachments_upper_kg < bridge.hardware_upper_kg:
        raise ValueError("receiver attachments must include the fasteners")
    issues = set()
    if (Decimal(str(layout["blank_upper_kg"]))+Decimal(str(spec.attachments_upper_kg))
            > Decimal(str(cfg.additional_upper_kg))):
        issues.add("receiver_attachment_budget")
    offset = layout["slide_offset_y_mm"]
    top = layout["slide_z_mm"]
    common = []
    for name, base in (("shoe", top), ("post", layout["shoe_top_z_mm"]),
                       ("arm", layout["tray_bottom_z_mm"]-bridge.arm_thickness_mm)):
        x, y, z = layout[name+"_size_mm"]
        mid = layout[name+"_y_mm"]-offset
        mass = float(_mass(math.prod((x, y, z)), bridge.density_upper_kg_m3, 0))
        common.append(_term(spec, name, mass, [-x/2, mid-y/2, base-top],
                            [x/2, mid+y/2, base-top+z], blank=True))
    ext = _attachment_bounds(bridge, layout, spec.attachment_extent_mm)
    common.append(_term(spec, "attachments", spec.attachments_upper_kg, [-v for v in ext], list(ext)))
    stations = []
    for row, product in zip(rows, trial.occupancy, strict=True):
        _, bodies = _placed(row, "released", load)
        low, high = _bounds(bodies["Receiver"])
        origin = [(low[0]+high[0])/2, offset, top]
        parts = list(common)

        def local(point):
            return [a-b for a, b in zip(point, origin, strict=True)]

        for name, key, mass in (("tray", "Receiver", tray["upper_kg"]),
                                ("work", f"Load{row['active']}_0", masses[product])):
            body = bodies[key]
            lo, hi = _bounds(body)
            # Added seats shift the rest centroid. Keep the uncut mass and
            # use the full envelope until the new part is measured separately.
            center = None if name == "tray" and getattr(bridge, "tray_mount", None) else local(_volume_center(body)[1])
            parts.append(_term(spec, name, mass, local(lo), local(hi), center=center))
        result = _station(spec, cycle, gravity, row["active"], product, parts)
        stations.append(result)
        issues.update(result["issues"])
    # The plate and attachment envelope may change after moving the slide.
    # Only the fixed arm, post, tray and workpiece constrain this necessary interval.
    ys = [end[1]+offset for s in stations for p in s["parts"] if p["name"] in ("arm", "post", "tray", "work")
          for end in p["bounds_mm"]]
    span = spec.span_limit_mm[1]-spec.error_mm
    lo, hi = max(ys)-span, min(ys)+span
    return dict(stations=stations, issues=sorted(issues), applied_attachment_extent_mm=ext, max_utilization=max(
        c["utilization"] for s in stations for c in s["cases"].values()),
        required_y_half_span_mm=(max(ys)-min(ys))/2+spec.error_mm,
        possible_slide_y_mm=[lo, hi] if lo <= hi else None,
        life_verified=False, production_release=False, purchase_authorized=False)

"""Two straight adjustment slots for a rigid device indexed before fastening."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .indexed_joint import IndexedJoint, fit_joint, required_stock, washer_limits
from .inline_mount import EPS, InlineMount, plan_inline_mount
from .ir import DrawingSpec, PartSpec
from .ir.resolve import resolve_part
from .rules import check_part, hole_edge_screen_mm, summarize
from .slot_layout import Allowance, Length, Position


class IndexedMount(_Input):
    basis: Label
    mount: InlineMount
    trial_no: str = Field(pattern=r"^TEST-[A-Za-z0-9_-]+$")
    pivot_mm: list[Position] = Field(min_length=2, max_length=2, description="绕垂直于板的 +Z 轴，首个座孔为 XY 原点")
    outlet_mm: list[Position] = Field(min_length=3, max_length=3, description="零位上游接头管口，朝 −X")
    half_angle_deg: float = Field(strict=True, gt=0., le=90.)
    shank_max_mm: Length
    valve_bore_min_mm: Length
    position_loss_mm: Allowance = Field(description="相对位置误差的合成距离，含角度、定位、孔位及加工损失")
    gap_mm: Length
    widths_mm: list[Length] = Field(min_length=1, max_length=32)
    width_error_mm: Allowance
    length_error_mm: Allowance = Field(description="槽端圆心距的双向偏差绝对值")
    pitch_step_mm: float = Field(strict=True, ge=.001, le=1e3)
    outline_step_mm: float = Field(strict=True, ge=.001, le=1e3)
    wall_mm: Length
    washer_land_min_mm: Length
    washer_od_max_mm: Length
    lip_mm: Length = Field(description="垫圈外缘在槽宽两侧所需的最小伸出量")
    arm_width_limit_mm: Length
    arm_height_limit_mm: Length = Field(description="孔排基准至立臂最高边的上限")
    fastening: IndexedJoint | None = Field(default=None, description="双面通栓，板侧一片平垫，阀侧直接坐平")

    @model_validator(mode="after")
    def limits(self):
        if j := self.fastening:
            if set(j.rooms) != {s.occurrence for s in self.mount.sites}:
                raise ValueError("supply tool access for every mounting station exactly once")
            if (j.shank_min_mm > self.shank_max_mm or j.valve_opening_max_mm < self.valve_bore_min_mm
                    or j.valve_land_min_mm <= j.valve_opening_max_mm or j.washer_relief_max_mm >= self.washer_land_min_mm
                    or j.plate_thickness_error_mm >= self.mount.thickness_mm
                    or min(j.head.relief_max_mm, j.nut.relief_max_mm) < self.shank_max_mm):
                raise ValueError("inconsistent bolt, washer, device or plate limits")
        if self.trial_no in {self.mount.plate_no, self.mount.spacer_no}:
            raise ValueError("use a new part number for the adjustable plate")
        if self.washer_land_min_mm > self.washer_od_max_mm:
            raise ValueError("washer land exceeds outer envelope")
        if len(set(self.widths_mm)) != len(self.widths_mm) or min(self.widths_mm) <= self.width_error_mm:
            raise ValueError("distinct nominal widths with positive lower limits required")
        for site in self.mount.sites:
            if (self.outlet_mm[0] <= site.near_mm[0] or
                    math.dist(self.outlet_mm[1:], site.near_mm[1:]) > EPS):
                raise ValueError("expected an exposed straight tube towards the valve along -X")
        return self


def _up(value, step):
    return math.ceil(value/step)*step


def _turn(q, point, angle):
    a = math.radians(angle)
    u, v = q.pivot_mm
    x, y = point[0]-u, point[1]-v
    return [u+x*math.cos(a)-y*math.sin(a), v+x*math.sin(a)+y*math.cos(a), *point[2:]]


def _track(q, x, y):
    dx, dy = x-q.pivot_mm[0], y-q.pivot_mm[1]
    radius = math.hypot(dx, dy)
    if radius <= EPS:
        raise ValueError("a hole at the pivot requires a round hole")
    alpha = math.radians(q.half_angle_deg)
    # The tangent endpoints bound the entire travel. Half the sagitta on either
    # side of the shifted chord minimises the worst transverse centre error.
    error = radius*math.sin(alpha/2)**2
    pitch = _up(2*radius*math.sin(alpha)+q.length_error_mm, q.pitch_step_mm)
    angle = math.degrees(math.atan2(-dx, dy)) % 180.
    center = [x-error*dx/radius, y-error*dy/radius]
    ends = [[center[0]+k*pitch*dy/(2*radius), center[1]-k*pitch*dx/(2*radius)] for k in (-1, 1)]
    return dict(home_mm=[x, y], radius_mm=radius, transverse_mm=error, center_mm=center,
                angle_deg=angle, end_centers_mm=ends, pitch_mm=pitch)


def _size(q, tracks, width, x, y):
    m = q.mount
    peak = max(t["transverse_mm"] for t in tracks)
    thin, thick = width-q.width_error_mm, width+q.width_error_mm
    gap = (thin-q.shank_max_mm)/2-peak-q.position_loss_mm
    lip = (q.washer_land_min_mm-thick)/2-peak-q.position_loss_mm
    washer_od = q.washer_od_max_mm
    if q.fastening:
        inner, outer, envelope = washer_limits(q)
        lip = outer-max(inner, thick/2+peak+q.position_loss_mm)
        washer_od = 2*envelope
    wall = max(m.min_wall_mm, q.wall_mm, hole_edge_screen_mm(thick))
    # Allow half the pitch growth at each end. Independently cover the washer
    # following the true arc, including its transverse excursion.
    tool = (thick+q.length_error_mm)/2+q.position_loss_mm
    cover = q.washer_od_max_mm/2+peak+q.position_loss_mm
    land = max(tool+wall, cover)
    points = [pt for t in tracks for pt in t["end_centers_mm"]]
    half = _up(max(m.hole_pitch_mm/2+m.margin_mm, max(abs(a-x) for a, _ in points)+land), q.outline_step_mm)
    top = _up(max(y+m.margin_mm, max(b for _, b in points)+land), q.outline_step_mm)
    stock = {}
    if q.fastening:
        need_half, need_top = required_stock(q, tracks, x)
        stock = dict(original_half_mm=half, original_top_mm=top,
                     required_half_mm=need_half, required_top_mm=need_top)
        land = max(land, tool+wall+q.fastening.plate_edge_loss_mm)
        half = _up(max(half, need_half, max(abs(a-x) for a, _ in points)+land), q.outline_step_mm)
        top = _up(max(top, need_top, max(b for _, b in points)+land), q.outline_step_mm)
    low = min(b for _, b in points)-land
    # Non-overlap of X projections is sufficient, not necessary.
    web = min(a for a, _ in tracks[1]["end_centers_mm"])-max(a for a, _ in tracks[0]["end_centers_mm"])-2*tool
    support = m.strip.end_mm+m.strip.placement_error_mm if m.strip else m.spacer_od_mm/2
    corner = -x-half-m.root_radius_mm-support
    valve_gap = (q.valve_bore_min_mm-q.shank_max_mm)/2-q.position_loss_mm
    margins = dict(slot_gap=gap-q.gap_mm, valve_gap=valve_gap-q.gap_mm, washer_lip=lip-q.lip_mm,
                   washer_pair=m.hole_pitch_mm-washer_od-2*q.position_loss_mm-q.gap_mm,
                   slot_web=web-wall, arm_root=low-m.margin_mm-m.root_radius_mm,
                   support_corner=corner-m.min_wall_mm, arm_width=q.arm_width_limit_mm-2*half,
                   arm_height=q.arm_height_limit_mm-top)
    return dict(width_mm=width, min_slot_gap_mm=gap, min_valve_gap_mm=valve_gap,
                min_lip_mm=lip, web_lower_mm=web, arm_half_mm=half, arm_top_mm=top, margins_mm=margins,
                issues=[k for k, v in margins.items() if v < -1e-10], **stock)


def _plate(q, baseline, tracks, size):
    raw = baseline["specs"]["plate"]["part"]
    raw.update(name="IndexedCarrier", part_no=q.trial_no, title="直通阀预调安装板")
    p = raw["parameters"]
    p.pop("ValveD")
    p.pop("Span")
    p.update(ArmHalf=size["arm_half_mm"], ArmTop=size["arm_top_mm"], SlotW=size["width_mm"])
    edge = f"Station{len(q.mount.sites[0].anchor_x_mm)-1}+Edge"
    raw["base"]["profile"]["points"] = [
        ["X-ArmHalf", "-Edge"], [edge, "-Edge"], [edge, "Edge"],
        ["X+ArmHalf", "Edge"], ["X+ArmHalf", "ArmTop"], ["X-ArmHalf", "ArmTop"]]
    anchor, _, root = raw["features"]
    root["points"] = [["X+ArmHalf", "Edge", "Thick/2"]]
    slots = []
    for i, t in enumerate(tracks, 1):
        a, b, length, angle = (f"Track{i}{suffix}" for suffix in ("X", "Y", "Pitch", "Angle"))
        p.update({a: t["center_mm"][0], b: t["center_mm"][1], length: t["pitch_mm"], angle: t["angle_deg"]})
        slots.append(dict(feature="hole", name=f"Slot{i}", type="slot", size="SlotW",
                          slot_length=length, slot_angle=angle, positions=[[a, b]]))
    raw["features"] = [anchor, *slots, root]
    part = PartSpec.model_validate(raw)
    model = resolve_part(part)
    sheet = DrawingSpec(model=part.name, sheet="A3", projection="first_angle", scale="auto", sections="none",
                        views=[dict(type=k) for k in ("front", "top", "left", "iso")],
                        title_block=dict(designer="AI", revision=q.mount.revision, Quantity=str(len(q.mount.sites))),
                        notes=["仅供试装评审，禁止投产。调整后锁紧，不作运转滑槽。",
                               "槽长按端圆心距标注，槽轴角相对 +X。零位及极限同步核对两孔。",
                               "调整时保持两管口同轴。孔位或转轴改变须重新计算两槽。"])
    return dict(part=part.model_dump(mode="json"), drawing=sheet.for_ai().planning_payload(),
                rules=summarize(check_part(model)), volume_mm3=model.volume_mm3)


def plan_indexed_mount(request):
    q = IndexedMount.model_validate(request)
    base = plan_inline_mount(q.mount)
    result = dict(status="hold", inputs=q.model_dump(mode="json"), production_release=False,
                  motion_authorized=False, purchase_authorized=False, plate=None, selected_width_mm=None,
                  issues=list(base["issues"]), pending=base["pending"]+[
                      "measured_pivot_and_index", "tube_insertion_bend_and_tail", "washer_contact_and_locking",
                      "valve_body_clearance_and_tool_access", "production_tolerances"])
    if not base["specs"]:
        return result
    x, y = base["valve_center_mm"]
    tracks = [_track(q, x+sign*q.mount.hole_pitch_mm/2, y) for sign in (-1, 1)]
    near = q.mount.sites[0].near_mm
    length = q.outlet_mm[0]-near[0]
    poses = []
    for deg in (-q.half_angle_deg, 0., q.half_angle_deg):
        port, valve = _turn(q, q.outlet_mm, deg), _turn(q, near, deg)
        poses.append(dict(angle_deg=deg, port_mm=port, valve_mm=valve, tube_span_mm=math.dist(port, valve),
                          fixed_valve_miss_mm=math.dist(valve, near), fixed_span_mm=math.dist(port, near),
                          holes_mm=[_turn(q, t["home_mm"], deg) for t in tracks]))
    candidates = [_size(q, tracks, width, x, y) for width in sorted(q.widths_mm)]
    result.update(tracks=tracks, poses=poses, exposed_mm=length, candidates=candidates)
    selected = next((r for r in candidates if not r["issues"]), None)
    if not selected:
        result["issues"].append("no_common_slot_width")
        return result
    plate = _plate(q, base, tracks, selected)
    if plate["rules"]["errors"]:
        result["issues"].append("plate_rules")
        result["plate_rules"] = plate["rules"]
        return result
    if q.fastening:
        joint = result["fastening"] = fit_joint(q, tracks, selected)
        if not joint["geometry_only"]:
            result["issues"].append("no_common_fastening")
        if not q.fastening.interface_confirmed:
            result["pending"].append("verified_device_seats_and_access")
        if not q.fastening.thread_confirmed:
            result["pending"].append("verified_bolt_and_nut_threads")
    return dict(result, selected_width_mm=selected["width_mm"], plate=plate)

"""Find penetration witnesses during a rigid rotation combined with axial feed."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Pose
from .ring_plate import RingFile
from .slot_layout import Allowance, Length, Position
from .stepped_joint import _rigid_matrix

Point = tuple[Position, Position, Position]


class TurnPoint(Strict):
    local_mm: Point
    display_offset: int | None = Field(None, ge=0, le=128 << 20, strict=True,
                                       description="使用保存的 SW 显示记录时，给出坐标字节偏移")


class ScrewPath(Strict):
    basis: Label
    spin: Literal["positive", "negative"] = Field(description="沿给定轴的右手正转或反转，均沿轴正向进给")
    moving: RingFile
    moving_pose: Pose
    configuration: Label | None = None
    points: dict[Label, TurnPoint] = Field(default_factory=dict, max_length=16)
    solid_clearance_mm: Allowance | None = Field(default=None,
        description="填写后以整个转动 STEP 实体核对与一个固定 STEP 的最小要求净距，另扣定位误差。不能用显示点代替实体。")
    obstacle: RingFile
    obstacle_pose: Pose
    position_error_mm: Allowance = Field(description="点位、姿态、进给和定位误差合成后的距离上界")
    max_checks: int = Field(128, ge=8, le=1024, strict=True, description="每点的细分测量上限，另查每个整圈")

    @model_validator(mode="after")
    def frame(self):
        if self.solid_clearance_mm is None and not self.points:
            raise ValueError("provide registered points or a solid clearance requirement")
        if self.solid_clearance_mm is not None and self.configuration is not None:
            raise ValueError("whole-body checking requires an independent STEP solid")
        _rigid_matrix(self.moving_pose)
        _rigid_matrix(self.obstacle_pose)
        if any((v.display_offset is not None) != bool(self.configuration) for v in self.points.values()):
            raise ValueError("saved display points require a configuration and offsets")
        return self


class ScrewMotion(ScrewPath):
    axis_origin_mm: Point
    axis: Point = Field(description="装配系中沿正向进给的单位向量")
    lead_mm: Length
    turns: int = Field(ge=1, le=128, strict=True)

    @model_validator(mode="after")
    def direction(self):
        if abs(math.hypot(*self.axis)-1.) > 1.e-9:
            raise ValueError("use a unit screw axis")
        return self


def trajectory(q, start):
    """Rodrigues rotation around a fixed line with a constant translation per turn."""
    n = tuple(a/math.hypot(*q.axis) for a in q.axis)
    relative = tuple(a-b for a, b in zip(start, q.axis_origin_mm))
    axial = math.sumprod(relative, n)
    radial = tuple(a-b*axial for a, b in zip(relative, n))
    tangent = tuple(n[i-2]*radial[i-1]-n[i-1]*radial[i-2] for i in range(3))
    speed = math.hypot(math.tau*math.hypot(*radial), q.lead_mm)

    def point(t):
        angle = math.tau*t*(1 if q.spin == "positive" else -1)
        return tuple(x+r*(math.cos(angle)-1)+v*math.sin(angle)+u*t*q.lead_mm
                     for x, r, v, u in zip(start, radial, tangent, n))
    return point, speed


def sweep_bounds(q, corners):
    """Enclose the helix by all rotations at every axial position, including both ends."""
    n = [v/math.hypot(*q.axis) for v in q.axis]
    low, high = [math.inf]*3, [-math.inf]*3
    radius = 0.
    for point in corners:
        rel = [v-o for v, o in zip(point, q.axis_origin_mm)]
        axial = math.sumprod(rel, n)
        r = math.hypot(*(x-axial*u for x, u in zip(rel, n)))
        radius = max(radius, r)
        for i, (origin, u) in enumerate(zip(q.axis_origin_mm, n)):
            center = origin+u*axial
            end = center+u*q.lead_mm*q.turns
            span = r*math.hypot(n[i-1], n[i-2])
            low[i] = min(low[i], center-span, end-span)
            high[i] = max(high[i], center+span, end+span)
    return (low, high), radius


def body_sweep(q, radius, measure, guard):
    """Use a swept chord plus feed to bound motion on each side of a midpoint."""
    from collections import deque

    if not math.isfinite(radius+guard) or min(radius, guard) < 0:
        raise ValueError("invalid motion bound")
    required = q.solid_clearance_mm
    queue = deque((i, i+1) for i in range(q.turns))
    pending, checks, lower, closest = 0, 0, math.inf, None

    def sample(t):
        nonlocal checks, closest
        gap, volume = measure(t)
        if not math.isfinite(gap+volume) or min(gap, volume) < 0:
            raise ValueError("invalid screw motion measurement")
        checks += 1
        item = dict(turns=t, gap_mm=gap, overlap_mm3=volume)
        if closest is None or gap < closest["gap_mm"]:
            closest = item
        return item

    def outcome(status, hit=None):
        return dict(status=status, hit=hit, closest_sample=closest, checks=checks,
                    pending_intervals=0 if hit else pending+len(queue),
                    clearance_lower_mm=lower if status == "clear" else None,
                    guard_mm=guard, required_mm=required, radius_bound_mm=radius)

    for t in range(q.turns+1):
        item = sample(t)
        if item["overlap_mm3"] or item["gap_mm"]+guard < required:
            return outcome("blocked", item)
    while queue and checks < q.turns+1+q.max_checks:
        lo, hi = queue.popleft()
        mid = (lo+hi)/2
        item = sample(mid)
        if item["overlap_mm3"] or item["gap_mm"]+guard < required:
            return outcome("blocked", item)
        half = (hi-lo)/2
        # half <= 1/2 turn. Chord length is monotone on that interval.
        loss = math.hypot(2*radius*math.sin(math.pi*half), q.lead_mm*half)
        bound = item["gap_mm"]-guard-loss
        if bound > required:
            lower = min(lower, bound)
        elif half < 1e-8 or item["gap_mm"] <= guard+required:
            pending += 1
        else:
            queue.extend(((lo, mid), (mid, hi)))
    return outcome("unresolved" if pending or queue else "clear")


def witness(q, start, measure, guard):
    """Distance to a closed boundary cannot change faster than the point moves."""
    from collections import deque

    at, speed = trajectory(q, start)
    count, pending, unknown = 0, deque(), 0

    def sample(t):
        p = at(t)
        d = measure(p)  # signed distance to the closest shell, negative inside
        if not math.isfinite(d):
            raise ValueError("non-finite point distance")
        return dict(turns=t, point_mm=p, signed_gap_mm=d)

    whole = [sample(t) for t in range(q.turns+1)]
    hit = next((m for m in whole if m["signed_gap_mm"] < -guard), None)
    if not hit:
        pending.extend((i, i+1) for i in range(q.turns))
    # Scan all turns at coarse resolution first, so a grazing surface
    # cannot consume the entire budget before a deeper intrusion.
    while pending and count < q.max_checks:
        lo, hi = pending.popleft()
        mid = (lo+hi)/2
        m = sample(mid)
        count += 1
        d = m["signed_gap_mm"]
        if d < -guard:
            hit = m
            break
        if d-guard > speed*(hi-lo)/2:
            continue
        if hi-lo < 1e-8:
            unknown += 1
            continue
        pending.extend(((lo, mid), (mid, hi)))
    if hit:
        delta = (-hit["signed_gap_mm"]-guard)/speed
        hit["inside_turns_open"] = [max(0., hit["turns"]-delta), min(q.turns, hit["turns"]+delta)]
    status = "penetration" if hit else "unresolved" if pending or unknown else "point_clear"
    return dict(status=status, whole_turns=whole, checks=len(whole)+count, hit=hit,
                speed_mm_per_turn=speed, pending_intervals=0 if hit else len(pending)+unknown)

"""Signed translations of one slotted plate over fixed parallel round rods."""
import math
from decimal import Decimal, localcontext
from itertools import product

from pydantic import Field, model_validator

from .ir.common import Strict
from .selection_order import screening_only
from .slot_layout import Allowance, Length, Position


class PatternSlot(Strict):
    name: str = Field(min_length=1, max_length=128)
    angle_deg: Position = Field(description="槽轴相对板 +X 逆时针方向，180° 等价")
    width_min_mm: Length
    pitch_min_mm: Allowance = Field(description="两端圆心距下限，0 表示圆孔")
    rod_max_mm: Length
    rod_minus_slot_mm: tuple[Position, Position] = Field(description="零位杆心减槽中心，板 XY 坐标")
    position_error_mm: Allowance | tuple[Allowance, Allowance] = Field(
        description="相对位置沿板 X、Y 的独立双向误差上界，单值表示两轴同界")
    clearance_mm: Allowance = Field(description="扣完位置误差后保留的单侧净距")


class PatternBoundary(Strict):
    opening_xy: tuple[Position, Position] = Field(description="板移动使净距增加的平面法向，自动归一化")
    gap_mm: Position = Field(description="零位到直边或挡肩的有符号法向净距，头部须预扣最大半径")
    reserve_mm: Allowance = Field(description="法向位置误差、尺寸误差和所需保留量之和")

    @model_validator(mode="after")
    def nonzero(self):
        if not any(self.opening_xy):
            raise ValueError("a boundary requires a nonzero opening direction")
        return self


class SlotPatternMotion(Strict):
    boundaries: dict[str, PatternBoundary] = Field(default_factory=dict, max_length=128,
        description="平移范围内始终有效的平面限位，按标识分别登记每个头部或挡肩")
    basis: str = Field(min_length=1, max_length=1024)
    slots: list[PatternSlot] = Field(min_length=1, max_length=128)
    directions: list[tuple[Position, Position]] = Field(
        min_length=1, max_length=64, description="非零板平移方向向量，各自通过零位，按单位方向给出有符号毫米区间")

    @model_validator(mode="after")
    def validate_pattern(self):
        names = {slot.name.strip() for slot in self.slots}
        if not self.basis.strip() or "" in names or len(names) != len(self.slots):
            raise ValueError("provide a basis and unique nonblank slot names")
        if any(not key.strip() or key != key.strip() or len(key) > 128 for key in self.boundaries):
            raise ValueError("provide named boundaries")
        if any(not x and not y for x, y in self.directions):
            raise ValueError("plate directions must be nonzero")
        return self


def _decimal(value):
    return Decimal(str(value))


def _unit(x, y):
    length = (x*x + y*y).sqrt()
    return x/length, y/length


def _axis(angle):
    # Reduce to ±45° before trig so cardinal axes and equal diagonals stay exact.
    angle = _decimal(angle)
    turns, offset = divmod(angle, 90)
    if abs(offset) > 45:
        step = 1 if offset > 0 else -1
        turns += step
        offset -= step * 90
    slope = offset/45 if abs(offset) == 45 else _decimal(math.tan(math.radians(float(offset))))
    return _unit(-slope, Decimal(1)) if turns % 2 else _unit(Decimal(1), slope)


def _local(point, axis):
    x, y = point
    a, b = axis
    return a*x + b*y, a*y - b*x


def _slice(point, direction, half, radius):
    """Clip point - t*direction to the straight strip and both complete end disks."""
    x, y = point
    dx, dy = direction
    intervals = []
    walls = []
    for pos, speed, extent in ((x, dx, half), (y, dy, radius)):
        if speed:
            walls.append(sorted(((pos-extent)/speed, (pos+extent)/speed)))
        elif abs(pos) > extent:
            break
    else:
        low = max(pair[0] for pair in walls)
        high = min(pair[1] for pair in walls)
        if low <= high:
            intervals.append((low, high))
    # Keep the supplied slope unnormalised until after clipping. Rounding a
    # unit vector first can turn a tangent into a miss.
    norm2 = dx*dx + dy*dy
    for center in {-half, half}:
        along, across = _local((x-center, y), direction)
        if (x-center)**2 + y*y == radius*radius:
            # Preserve an exact root at zero on an arc, including tangency.
            intervals.append(sorted((Decimal(0), 2*along/norm2)))
            continue
        discriminant = norm2 * radius**2 - across**2
        if discriminant >= 0:
            root = discriminant.sqrt()
            intervals.append(((along-root)/norm2, (along+root)/norm2))
    # The union is convex, so no gap can occur on a line through it.
    if intervals:
        return min(lo for lo, _ in intervals), max(hi for _, hi in intervals)
    return None


def _prepared(slot):
    radius = (_decimal(slot.width_min_mm) - _decimal(slot.rod_max_mm))/2 - _decimal(slot.clearance_mm)
    error = slot.position_error_mm
    ex, ey = map(_decimal, error if isinstance(error, tuple) else (error, error))
    x, y = map(_decimal, slot.rod_minus_slot_mm)
    axis = _axis(slot.angle_deg if slot.pitch_min_mm else 0)
    # In the plate frame, every admissible error lies in the convex hull of
    # these vertices. Rotate the vertices, not an axis-aligned enclosing box.
    corners = [_local(p, axis) for p in product({x-ex, x+ex}, {y-ey, y+ey})]
    return slot.name, axis, _decimal(slot.pitch_min_mm)/2, radius, corners


def _slot_interval(direction, axis, half, radius, corners):
    if radius < 0:
        return None
    local_direction = _local(direction, axis)
    pairs = []
    for point in corners:
        pair = _slice(point, local_direction, half, radius)
        if pair is None:
            return None
        pairs.append(pair)
    low = max(lo for lo, _ in pairs)
    high = min(hi for _, hi in pairs)
    return (low, high) if low <= high else None


def _direction(vector, slots, boundaries):
    direction = tuple(map(_decimal, vector))
    length = sum(v*v for v in direction).sqrt()
    unit = [float(v/length) for v in direction]
    bounds = {name: _slot_interval(direction, *geometry) for name, *geometry in slots}

    def millimetres(pair):
        return [float(t*length) if t else 0. for t in pair] if pair else None

    missing = [name for name, pair in bounds.items() if pair is None]
    result = dict(unit_xy=unit, interval_mm=None, zero_feasible=False,
                  lower_slots=[], upper_slots=[], infeasible_slots=missing,
                  slots=[dict(name=name, interval_mm=millimetres(pair))
                         for name, pair in bounds.items()])
    if missing:
        return dict(result, reason="slot_infeasible")
    low = max(lo for lo, _ in bounds.values())
    high = min(hi for _, hi in bounds.values())
    result.update(lower_slots=[name for name, (lo, _) in bounds.items() if lo == low],
                  upper_slots=[name for name, (_, hi) in bounds.items() if hi == high])
    if low > high:
        return dict(result, reason="disjoint_intervals")
    if boundaries:
        result.update(slot_only_mm=millimetres((low, high)), lower_boundaries=[], upper_boundaries=[])
        limits = {}
        for name, edge in boundaries.items():
            x, y = map(_decimal, edge.opening_xy)
            rate = x*direction[0]+y*direction[1]
            slack = _decimal(edge.gap_mm)-_decimal(edge.reserve_mm)
            if not rate:
                if slack < 0:
                    return dict(result, reason="parallel_boundary", blocked_by=name)
                continue
            # Solve in the same unnormalised line parameter as the slots.
            limit = -slack*(x*x+y*y).sqrt()/rate
            limits[name] = (rate, limit)
            if rate > 0:
                low = max(low, limit)
            else:
                high = min(high, limit)
        result.update(lower_slots=[name for name, (lo, _) in bounds.items() if lo == low],
                      upper_slots=[name for name, (_, hi) in bounds.items() if hi == high],
                      lower_boundaries=[k for k, (s, t) in limits.items() if s > 0 and t == low],
                      upper_boundaries=[k for k, (s, t) in limits.items() if s < 0 and t == high])
        if low > high:
            return dict(result, reason="boundary_conflict")
    return dict(result, interval_mm=millimetres((low, high)), zero_feasible=low <= 0 <= high)


@screening_only
def plan_slot_pattern_motion(request: SlotPatternMotion) -> dict:
    """Independent line sections through the datum, not simultaneous Cartesian limits."""
    with localcontext() as ctx:
        ctx.prec = 40
        slots = [_prepared(slot) for slot in request.slots]
        rows = [_direction(vector, slots, request.boundaries) for vector in request.directions]
    return dict(ok=True, basis=request.basis, geometry_only=True, motion_authorized=False,
                zero_feasible=all(row["zero_feasible"] for row in rows), directions=rows)

"""Sequential installation of fittings on multiple faces, with fixed surroundings."""
from graphlib import CycleError, TopologicalSorter
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Pose
from .port_seat import PortSeat
from .ring_plate import RingFile
from .selection_order import screening_only
from .slot_layout import Allowance, Position
from .stepped_joint import _rigid_matrix

Shift = tuple[Position, Position, Position]


class FixedPart(Strict):
    part: RingFile
    pose: Pose

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.pose)
        return self


class VoidWindow(Strict):
    anchor: Label = Field(description="局部孔腔跟随装配中的哪一件平移")
    low_mm: Shift
    high_mm: Shift

    @model_validator(mode="after")
    def nonempty(self):
        if any(b-a <= 1e-5 for a, b in zip(self.low_mm, self.high_mm)):
            raise ValueError("expected a nonempty window in assembly coordinates")
        return self


class PassageCheck(Strict):
    host_port: Label = Field(description="使用此孔口登记的宿主 STEP 和位姿")
    first: VoidWindow
    second: VoidWindow
    required_web_mm: Allowance = Field(description="仅针对两个局部孔腔，另查实际加工误差与全局壁厚")
    error_mm: Allowance = Field(description="局部孔面与位置误差合计上界")


class PortOrder(Strict):
    basis: Label
    ports: dict[Label, PortSeat] = Field(min_length=1, max_length=24)
    fixed: dict[Label, FixedPart] = Field(default_factory=dict, max_length=12)
    offsets_mm: dict[Label, dict[Label, Shift]] = Field(default_factory=dict, max_length=12,
        description="候选布局分别列出所有孔中心和固定邻件相对登记位置的平移向量，保持原朝向。")
    passages: dict[Label, PassageCheck] = Field(default_factory=dict, max_length=32)
    clearance_mm: Allowance
    relative_error_mm: Allowance = Field(description="任意两件的几何、位置与朝向误差合计的最大位移")

    @model_validator(mode="after")
    def references(self):
        if self.ports.keys() & self.fixed.keys() or any(v.neighbors for v in self.ports.values()):
            raise ValueError("distinct names and no separate neighbor probes required")
        names = self.ports.keys() | self.fixed.keys()
        if len(names) < 2 or any(row.keys() != names for row in self.offsets_mm.values()):
            raise ValueError("include all fittings and obstacles in each layout")
        for check in self.passages.values():
            if check.host_port not in self.ports or {check.first.anchor, check.second.anchor} - names:
                raise ValueError("unknown passage host or shift reference")
        return self


def _gap(profile, center, fixed, offset):
    """Distance of nested semi-infinite swept cylinders to boxes enclosing the fixed boundary."""
    axis, sign = profile["axis"], profile["sign"]
    i, j = (axis+1) % 3, (axis+2) % 3
    pos = [x-y for x, y in zip(center, offset)]
    steps = profile["steps"]
    # Any intersection, even containment, reaches the fixed boundary along the
    # outward ray. Hence bounding every boundary face suffices for separation.
    def lower(bounds):
        lo, hi = bounds
        radial = math.hypot(*(max(0., lo[d]-pos[d], pos[d]-hi[d]) for d in (i, j)))
        top = sign*((hi if sign > 0 else lo)[axis]-pos[axis])
        return min(math.hypot(max(0., radial-radius), max(0., start-top)) for start, radius in steps)

    bound = min(lower(box) for box in fixed["faces"])
    # A rotated enclosing box can distinguish a curved beam from its box corner.
    for c, s, lo, hi in fixed.get("projections", {}).get(axis, ()):
        t = c*pos[i]+s*pos[j]
        bound = max(bound, max(lo-t, t-hi)-steps[-1][1])
    return bound


def _order(q, geometry, offsets, inspect, cache):
    graph = TopologicalSorter()
    pairs, blockers, forced = [], [], []
    centers = {k: [x+y for x, y in zip(port.center_mm, offsets[k])] for k, port in q.ports.items()}
    for moving in sorted(centers):
        graph.add(moving)
        for fixed in sorted(geometry.keys()-{moving}):
            a, b = geometry[moving], geometry[fixed]
            guard = q.relative_error_mm+a["tolerance_mm"]+b["tolerance_mm"]+1e-6
            key = moving, fixed, tuple(x-y for x, y in zip(centers[moving], offsets[fixed]))
            if key not in cache:
                cache[key] = _gap(a, centers[moving], b, offsets[fixed])-guard
            gap = cache[key]
            record = dict(moving=moving, fixed=fixed, clearance_lower_mm=gap, guard_mm=guard)
            pairs.append(record)
            if gap <= q.clearance_mm:
                if fixed in centers:
                    # Cannot prove moving can turn after fixed. Try moving first.
                    graph.add(fixed, moving)
                    forced.append([moving, fixed])
                else:
                    blockers.append([moving, fixed])
    cycle = []
    try:
        order = list(graph.static_order())
    except CycleError as exc:
        cycle = list(exc.args[1])
        order = []
    if blockers:
        order = []
    rank = {k: i for i, k in enumerate(order)}
    selected = [r for r in pairs if order and
                (r["fixed"] not in rank or rank[r["fixed"]] < rank[r["moving"]])]
    worst = min(selected, key=lambda r: r["clearance_lower_mm"], default=None)
    fixed_pairs, passages = inspect(offsets)
    issues = []
    if not order:
        issues.append("order_unresolved")
    if any(r["status"] != "separated" for r in fixed_pairs):
        issues.append("fixed_contacts_or_overlap")
    if any(r["status"] != "separated" for r in passages.values()):
        issues.append("passage_review")
    return dict(status="hold", issues=issues, fixed_pairs=fixed_pairs, passages=passages,
                fitting_status="separated" if order else "unresolved", order=order, precedence=forced,
                cycle=cycle, unresolved_fixed=blockers, centers_mm=centers, checked=len(selected),
                limiting_pair=worst, pairs=pairs)


@screening_only
def plan_order(q, geometry, inspect):
    cache = {}
    return dict(basis=q.basis, scope="fitting_sweeps_and_local_checks",
                profiles={k: {a: v for a, v in obj.items() if a not in ("faces", "projections")}
                          for k, obj in geometry.items()},
                current=_order(q, geometry, dict.fromkeys(geometry, (0., 0., 0.)), inspect, cache),
                trials={k: _order(q, geometry, row, inspect, cache) for k, row in q.offsets_mm.items()},
                host_verified=False, mounting_verified=False, motion_authorized=False)

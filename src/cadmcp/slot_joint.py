"""Screen direct-bearing fasteners for a translating plate with parallel through slots."""
from decimal import Decimal
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .annular_support import _cap
from .blind_screw import blind_screw
from .ir.common import Strict
from .selection_order import screening_only
from .slot_layout import Allowance, Length, Position, SlotLayout, _d, plan_slot_layout


class JointDimension(Strict):
    nominal_mm: Length
    error_mm: Allowance

    @model_validator(mode="after")
    def positive(self):
        if self.nominal_mm <= self.error_mm:
            raise ValueError("dimension must remain positive")
        return self


class DirectScrew(Strict):
    code: str = Field(min_length=1, max_length=100)
    length: JointDimension = Field(description="头下至杆端长度")
    head_max_mm: Length = Field(description="头部最大外径，含凸缘")
    bearing_outer_min_mm: Length = Field(description="保证平贴环面外径下限")
    bearing_inner_max_mm: Length = Field(description="保证平贴环面内径上限，含根部圆角影响")
    tool_max_mm: Length = Field(description="沿轴直入工具的最大回转直径")
    unit_cost: Allowance

    @model_validator(mode="after")
    def bearing(self):
        if not self.code.strip() or not self.bearing_inner_max_mm < self.bearing_outer_min_mm <= self.head_max_mm:
            raise ValueError("invalid screw code or bearing annulus")
        return self


class PlateZone(Strict):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["post", "opening"] = Field(description="随板圆柱占位或禁止头部覆盖的圆形开口")
    at_mm: tuple[Position, Position]
    diameter_max_mm: Length
    location_mm: Allowance = Field(description="各轴位置偏差上界")


class ZoneMove(Strict):
    name: str = Field(min_length=1, max_length=100)
    step_mm: tuple[Position, Position] = Field(description="允许调整的 XY 向量，每次一步")
    max_steps: int = Field(strict=True, ge=1, le=32)
    basis: str = Field(min_length=1, max_length=1024, description="允许移动该占位的依据和边界")


class SlotJoint(Strict):
    basis: str = Field(min_length=1, max_length=1024, description="同一配作螺纹、工况和选型数据依据")
    layout: SlotLayout
    grip: JointDimension = Field(description="头部直接压紧的板厚，板与攻牙面贴合")
    thread_depth: JointDimension
    pilot_depth: JointDimension = Field(description="底孔直段，不含钻尖")
    min_projection_mm: Length
    min_thread_margin_mm: Allowance
    min_side_area_mm2: Length = Field(description="两侧分别要求的最小几何支承面积")
    clearance_mm: Allowance = Field(description="头部与板边、邻孔、邻头及工具与障碍的最小净距")
    edge_loss_mm: Allowance = Field(description="板边和各开口因倒角等损失的单边平面宽度")
    hardware: list[DirectScrew] = Field(min_length=1, max_length=24)
    zones: list[PlateZone] = Field(max_length=64)
    relocation: ZoneMove | None = None

    @model_validator(mode="after")
    def compatible(self):
        rods = {r.diameter_max_mm for r in self.layout.rods}
        if len(rods) != 1 or not self.basis.strip():
            raise ValueError("one common rod diameter and a joint basis required")
        if len({h.code for h in self.hardware}) != len(self.hardware):
            raise ValueError("duplicate screw code")
        if any(h.bearing_inner_max_mm < max(rods) for h in self.hardware):
            raise ValueError("bearing inner diameter cannot be smaller than the rod")
        if len({z.name for z in self.zones}) != len(self.zones) or any(not z.name.strip() for z in self.zones):
            raise ValueError("expected unique zone names")
        if move := self.relocation:
            if move.name not in {z.name for z in self.zones} or not any(move.step_mm) or not move.basis.strip():
                raise ValueError("identify one movable zone, basis and nonzero step")
        return self


def _stack(req, screw):
    inputs = dict(min_projection_mm=req.min_projection_mm, min_thread_margin_mm=req.min_thread_margin_mm)
    for key in ("grip", "thread_depth", "pilot_depth", "length"):
        size = screw.length if key == "length" else getattr(req, key)
        inputs[key + "_mm"] = size.nominal_mm
        inputs[key + "_lower_mm"] = -size.error_mm
        inputs[key + "_upper_mm"] = size.error_mm
    return blind_screw(inputs)


def _distance(p, q, start, end, half_length, error):
    """Closest approach of a moving point to a parallel segment in axial/lateral coordinates.

    Both location boxes are included in error. Return a witness displacement in
    rod-relative coordinates, even when the worst case lies inside the stroke.
    """
    delta = q[0] - p[0]
    at = min(end, max(start, delta))
    axial = max(0, abs(delta - at) - half_length - error)
    lateral = max(0, abs(q[1] - p[1]) - error)
    return Decimal(axial**2 + lateral**2).sqrt(), at


def _clearances(req, layout, fixed=None):
    spec = req.layout
    sign = 1 if spec.moving == "rods" else -1
    lo, hi = sorted(sign * _d(t) for t in spec.travel_mm)

    def coord(xy):
        x, y = map(_d, xy)
        return (x, y) if spec.axis == "x" else (y, x)

    a, b = (size / 2 for size in coord(spec.plate_mm))
    er, es = _d(spec.rod_location_mm), _d(spec.slot_location_mm)
    lip = _d(req.edge_loss_mm)
    half = (_d(layout["center_distance_mm"]) + _d(spec.pitch_error_mm)) / 2
    radius = (_d(layout["feature"]["size"]) + _d(spec.width_error_mm)) / 2
    rods = [coord(r.at_mm) for r in spec.rods]
    slots = [coord(p) for p in layout["feature"]["positions"]]
    zones = [(z, coord(z.at_mm), _d(z.diameter_max_mm)/2, _d(z.location_mm)) for z in req.zones]
    nearest = {} if fixed is None else fixed.copy()

    def keep(key, distance, i, other, at=None):
        if key not in nearest or distance < nearest[key][0]:
            nearest[key] = (distance, dict(rod_index=i, other=other,
                                          travel_mm=None if at is None else float(sign * at)))

    if fixed is None:
        for i, p in enumerate(rods):
            for t in (lo, hi):
                keep("edge", min(a - abs(p[0]+t), b - abs(p[1])) - er - lip, i, "plate", t)
            for j, q in enumerate(slots):
                if i != j:
                    d, t = _distance(p, q, lo, hi, half, er+es)
                    keep("slot", d - radius - lip, i, j, t)
        # All heads translate together. Sweeping both independently gives false conflicts.
        for i, j in combinations(range(len(rods)), 2):
            d, _ = _distance(rods[i], rods[j], 0, 0, 0, 2*er)
            keep("centers", d, i, j)
    # Cache all invariant comparisons. During a search only one zone changes.
    moving = req.relocation.name if req.relocation else None
    for z, q, r, ez in zones:
        if (z.name == moving) != (fixed is not None):
            continue
        keep("zone_edge", min(a-abs(q[0]), b-abs(q[1])) - r - ez, None, z.name)
        for i, (p, s) in enumerate(zip(rods, slots, strict=True)):
            d, t = _distance(p, q, lo, hi, 0, er+ez)
            keep(z.kind, d - r - (lip if z.kind == "opening" else 0), i, z.name, t)
            d, _ = _distance(s, q, 0, 0, half, es+ez)
            keep("zone_web", d - radius - r, i, z.name)
    for (z, p, r, e), (other, q, radius2, e2) in combinations(zones, 2):
        if (moving in (z.name, other.name)) != (fixed is not None):
            continue
        d, _ = _distance(p, q, 0, 0, 0, e+e2)
        keep("zone_pair", d - r - radius2, None, [z.name, other.name])
    return nearest, radius + lip + er + es


def _screen(req, screw, stack, nearest, strip):
    outer = _d(screw.head_max_mm)/2
    tool = _d(screw.tool_max_mm)/2
    clearance = _d(req.clearance_mm)
    needs = {"edge": outer, "slot": outer, "opening": outer, "post": max(outer, tool),
             "centers": outer + max(outer, tool), "zone_web": 0, "zone_edge": 0, "zone_pair": 0}
    checks, failures = {}, list(stack["failures"])
    bearing = _d(screw.bearing_outer_min_mm)/2
    for key, (d, witness) in nearest.items():
        gap = d - needs[key]
        required = _d(req.layout.web_mm) if key.startswith("zone_") else clearance
        checks[key] = dict(**witness, gap_mm=float(gap), required_mm=float(required))
        if gap < required:
            failures.append(key)
        if key in ("edge", "slot", "opening", "post"):
            bearing = min(bearing, d)
    # Discard the infinite strip containing the entire own slot. The smaller
    # side cap of the remaining guaranteed flat annulus bounds BOTH sides.
    inner = _d(screw.bearing_inner_max_mm)/2
    area = 0.
    if bearing > max(inner, strip):
        area = max(0., _cap(float(bearing), float(strip)) - _cap(float(inner), float(strip)))
    if area < req.min_side_area_mm2:
        failures.append("side_support")
    return dict(code=screw.code, axial=stack, clearances=checks, side_area_lower_mm2=area,
                failures=failures, feasible=not failures)


def _compare(request, layouts, hardware, invariant):
    rows = []
    for index, item in enumerate(layouts):
        if not item["feasible"]:
            continue
        nearest, strip = invariant[index]
        if request.relocation:
            nearest, strip = _clearances(request, item, nearest)
        for screw, stack in hardware:
            row = _screen(request, screw, stack, nearest, strip)
            cost = _d(item["estimated_cost"]) + _d(screw.unit_cost) * len(request.layout.rods)
            rows.append(dict(**row, layout_index=index, estimated_cost=float(cost)))
    chosen = min((i for i, row in enumerate(rows) if row["feasible"]),
                 key=lambda i: (rows[i]["estimated_cost"], -rows[i]["side_area_lower_mm2"]), default=None)
    return rows, chosen


@screening_only
def plan_slot_joint(request: SlotJoint) -> dict:
    """Find the first permitted placement with viable hardware, then rank costs."""
    layouts = plan_slot_layout(request.layout)["candidates"]
    hardware = [(s, _stack(request, s)) for s in request.hardware]
    invariant = {i: _clearances(request, item) for i, item in enumerate(layouts) if item["feasible"]}
    initial, chosen = _compare(request, layouts, hardware, invariant)
    rows = initial
    move = request.relocation
    attempts = []
    zones = request.zones
    if move and chosen is None and initial:
        index = next(i for i, z in enumerate(zones) if z.name == move.name)
        zone = zones[index]
        for step in range(1, move.max_steps + 1):
            target = tuple(float(_d(x) + step * _d(delta))
                           for x, delta in zip(zone.at_mm, move.step_mm, strict=True))
            if max(map(abs, target)) > 1e6:
                break
            trial = list(zones)
            trial[index] = zone.model_copy(update={"at_mm": target})
            results, chosen = _compare(request.model_copy(update={"zones": trial}), layouts, hardware, invariant)
            attempts.append(dict(step=step, at_mm=list(target), feasible=chosen is not None,
                                 failures=sorted({reason for row in results for reason in row["failures"]})))
            if chosen is not None:
                rows, zones = results, trial
                break
    return dict(ok=True, geometry_only=True, production_release=False, status="hold" if chosen is None else "trial",
                selected=chosen, combinations=rows, layouts=layouts, request=request.model_dump(mode="json"),
                evaluated_zones=[z.model_dump(mode="json") for z in zones], attempts=attempts,
                initial_combinations=initial if rows is not initial else None)

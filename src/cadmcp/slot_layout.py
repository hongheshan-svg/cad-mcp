"""Inverse layout of parallel through slots on a rectangular blank, in mm."""
from decimal import ROUND_CEILING, Decimal
from itertools import combinations
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .selection_order import screening_only

Length = Annotated[float, Field(strict=True, gt=0, le=1e6)]
Allowance = Annotated[float, Field(strict=True, ge=0, le=1e6)]
Position = Annotated[float, Field(strict=True, ge=-1e6, le=1e6)]


class SlotRod(Strict):
    at_mm: tuple[Position, Position] = Field(description="零位杆心，板中心为原点，按 XY 顺序")
    diameter_max_mm: Length


class SlotTool(Strict):
    width_mm: Length
    setup_cost: Allowance
    cost_per_mm: Allowance = Field(description="单槽每毫米端圆心距的试算费用，同一币种")


class SlotLayout(Strict):
    basis: str = Field(min_length=1, max_length=1024)
    plate_mm: tuple[Length, Length] = Field(description="板在 XY 两向保证可用的最小尺寸")
    rods: list[SlotRod] = Field(min_length=1, max_length=64)
    axis: Literal["x", "y"]
    moving: Literal["rods", "plate"]
    travel_mm: tuple[Position, Position] = Field(description="含零位的有向位移区间，沿正轴为正")
    tools: list[SlotTool] = Field(min_length=1, max_length=32)
    pitch_step_mm: Length = Field(ge=1e-6)
    pitch_error_mm: Allowance = Field(description="两端圆心距的双向偏差绝对值")
    width_error_mm: Allowance
    rod_location_mm: Allowance = Field(description="每根杆在各轴独立的位置误差上界，含定位及装配偏差")
    slot_location_mm: Allowance = Field(description="每个槽中心在各轴独立的位置误差上界")
    gap_mm: Allowance = Field(description="扣除偏差后仍需保留的单侧净隙")
    web_mm: Length = Field(description="槽至板边及槽间的最小余壁")

    @model_validator(mode="after")
    def validate_range(self):
        lo, hi = self.travel_mm
        if not self.basis.strip() or not (lo <= 0 <= hi and lo < hi):
            raise ValueError("请提供试算依据及包含零位的非零行程")
        return self


def _d(value):
    return Decimal(str(value))


def _candidate(req, tool):
    along = int(req.axis == "y")
    across = 1 - along
    lo, hi = map(_d, req.travel_mm)
    if req.moving == "plate":
        lo, hi = -hi, -lo
    points = [tuple(map(_d, rod.at_mm)) for rod in req.rods]
    width = _d(tool.width_mm)
    w_min, w_max = width - _d(req.width_error_mm), width + _d(req.width_error_mm)
    loc = _d(req.slot_location_mm)
    error = _d(req.rod_location_mm) + loc
    diameter = _d(max(rod.diameter_max_mm for rod in req.rods))
    radius = (w_min - diameter) / 2 - _d(req.gap_mm)
    row = dict(tool=tool.model_dump(), feasible=False)
    if radius < error:
        return dict(row, reason="transverse_clearance")

    arc = ((radius - error) * (radius + error)).sqrt()
    step, tol = _d(req.pitch_step_mm), _d(req.pitch_error_mm)
    # The shortest grid pitch with positive minimum straight length. Increasing
    # it expands the travel window and shrinks the edge window at the same rate.
    needed = hi - lo + 2 * (error - arc) + tol
    count = max((needed / step).to_integral_value(rounding=ROUND_CEILING), tol // step + 1)
    pitch = count * step
    reach = (pitch - tol) / 2 + arc - error
    outer = pitch + tol
    row.update(center_distance_mm=float(pitch), overall_mm=float(pitch + width))
    web = _d(req.web_mm)
    half = [_d(size) / 2 - w_max / 2 - loc for size in req.plate_mm]
    half[along] -= outer / 2
    # Keep a common shift to preserve the installation pattern. Clip its
    # midpoint to both end constraints and all four finished edges.
    left = max(hi - reach, max(web - half[along] - p[along] for p in points))
    right = min(lo + reach, min(half[along] - web - p[along] for p in points))
    if left > right or any(half[across] - abs(p[across]) < web for p in points):
        return dict(row, reason="edge_or_stroke")
    shift = min(right, max(left, (hi + lo) / 2))
    positions = [[float(x), float(y)] for x, y in points]
    for pos, p in zip(positions, points, strict=True):
        pos[along] = float(p[along] + shift)
    # Recompute limits from the coordinates and pitch sent to the CAD layer.
    centers = [tuple(map(_d, p)) for p in positions]
    pitch = _d(row["center_distance_mm"])
    outer = pitch + tol
    reach = (pitch - tol) / 2 + arc - error
    shifts = [q[along] - p[along] for p, q in zip(points, centers, strict=True)]
    low, high = max(shifts) - reach, min(shifts) + reach
    if low > lo or high < hi or pitch <= tol:
        return dict(row, reason="rounded_stroke")
    if req.moving == "plate":
        low, high = -high, -low
    edge = min(_d(req.plate_mm[i]) / 2 - abs(p[i]) - loc - w_max / 2
               - (outer / 2 if i == along else 0) for p in centers for i in (0, 1))
    if edge < web:
        return dict(row, reason="rounded_edge")
    pair = None
    for p, q in combinations(centers, 2):
        dx = max(0, abs(p[along] - q[along]) - outer - 2 * loc)
        dy = max(0, abs(p[across] - q[across]) - 2 * loc)
        distance = Decimal(dx * dx + dy * dy).sqrt() - w_max
        pair = distance if pair is None else min(pair, distance)
    if pair is not None and pair < web:
        return dict(row, reason="between_slots", pair_web_mm=float(pair))
    cost = _d(tool.setup_cost) + _d(tool.cost_per_mm) * len(points) * pitch
    return dict(row, feasible=True, estimated_cost=float(cost), interval_mm=[float(low), float(high)],
                edge_web_mm=float(edge), pair_web_mm=None if pair is None else float(pair),
                feature=dict(feature="hole", name="Slots", face="top", type="slot", size=tool.width_mm,
                             slot_length=float(pitch), slot_angle=90 * along, positions=positions))


@screening_only
def plan_slot_layout(request: SlotLayout) -> dict:
    """Return only geometric trial candidates. No material or strength assumptions."""
    rows = [_candidate(request, tool) for tool in request.tools]
    options = [i for i, row in enumerate(rows) if row["feasible"]]
    selected = min(options, key=lambda i: (rows[i]["estimated_cost"], rows[i]["overall_mm"]), default=None)
    return dict(ok=True, geometry_only=True, status="trial" if options else "hold",
                request=request.model_dump(mode="json"), candidates=rows, selected=selected)

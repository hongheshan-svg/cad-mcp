"""Conservative planar location bounds for a rigid plate on round clearance holes."""
import math
from decimal import Decimal
from itertools import combinations

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position

XY = tuple[Position, Position]


class HoleProcess(Strict):
    code: Label
    basis: Label = Field(description="本孔组加工和检验能力、同币种增量报价及适用条件的依据")
    hole_mm: tuple[Length, Length] = Field(description="本工艺保证的孔径上下限，须在原许可范围内")
    hole_center_mm: Allowance = Field(description="相对于共同基准的单孔径向误差上限")
    lot_cost: Allowance = Field(description="整批一次性增量费用")
    piece_cost: Allowance = Field(description="每件全部孔的增量费用，含检验，不含整批费用")
    setups: int = Field(strict=True, ge=0, le=10000, description="每件新增装夹次数")


class MountFit(Strict):
    basis: Label = Field(description="孔、有效杆径、轴线偏差及工作点限值的依据，平面刚体试算")
    hole_mm: tuple[Length, Length] = Field(description="同组圆通孔的直径上下限")
    body_mm: tuple[Length, Length] = Field(description="穿过夹持区的有效外径上下限，须有连续圆柱约束的依据")
    hole_center_mm: Allowance = Field(description="每个实际孔心相对理论位置的径向误差上界")
    body_center_mm: Allowance = Field(description="装入后各杆轴相对理论位置的径向误差上界，含螺纹浮动")
    point_error_mm: Allowance = Field(description="各工作点相对移动件基准的径向误差上界")
    assembly_margin_mm: Allowance = Field(description="名义对正时每孔最小径向装入余量")
    max_offset_mm: Length = Field(description="单次装入工作点相对名义位置的最大允许平面偏移")
    max_refit_mm: Length = Field(description="任意两次装入间允许的最大工作点距离，非正负半幅")
    processes: list[HoleProcess] | None = Field(None, min_length=1, max_length=12,
        description="可选的互斥加工报价。提供后仅从清单选择，原工艺也须明确列出")

    @model_validator(mode="after")
    def ordered(self):
        if any(lo > hi for lo, hi in (self.hole_mm, self.body_mm)):
            raise ValueError("inverted diameter limits")
        codes = set()
        for process in self.processes or ():
            code = process.code.strip().casefold()
            if code in codes:
                raise ValueError("duplicate hole process code")
            codes.add(code)
            lo, hi = process.hole_mm
            if not (self.hole_mm[0] <= lo <= hi <= self.hole_mm[1] and process.hole_center_mm <= self.hole_center_mm):
                raise ValueError("process outside original diameter or center limits")
        return self


class MountPlay(Strict):
    fit: MountFit
    quantity: int = Field(default=1, strict=True, ge=1, le=1000000, description="同批同工艺零件数，每件一组孔")
    sites_xy_mm: list[XY] = Field(min_length=2, max_length=32, description="同一平面内有明确一一对应的孔组中心")
    points_xy_mm: list[XY] = Field(min_length=1, max_length=64, description="同一基准下的工作点，按输入顺序逐点核算")

    @model_validator(mode="after")
    def spacing(self):
        if any(math.dist(a, b) < 1e-6 for a, b in combinations(self.sites_xy_mm, 2)):
            raise ValueError("duplicate or unresolved fastener centers")
        return self


def screen_play(request: MountPlay) -> dict:
    """Keep the carrier, working points and acceptance limits identical for every quote."""
    fit = request.fit
    if not fit.processes:
        return _bounds(request)
    trials = []
    best = chosen = None
    for index, process in enumerate(fit.processes):
        narrowed = fit.model_copy(update=dict(processes=None, hole_mm=process.hole_mm,
                                               hole_center_mm=process.hole_center_mm))
        result = _bounds(request.model_copy(update={"fit": narrowed}))
        cost = Decimal(str(process.lot_cost)) + request.quantity*Decimal(str(process.piece_cost))
        row = dict(**process.model_dump(mode="json"), total_cost=float(cost),
                   issues=result["issues"], insertion_radial_mm=result["insertion_radial_mm"],
                   offset_bound_mm=result.get("offset_bound_mm"), refit_bound_mm=result.get("refit_bound_mm"))
        trials.append(row)
        rank = (cost, process.setups, index)
        if not row["issues"] and (best is None or rank < best):
            best, chosen = rank, result
    if chosen is None:
        # Retain the original envelope for diagnosis only. It is never an unquoted fallback.
        chosen = _bounds(request)
        chosen["issues"].append("no_hole_process")
        chosen["status"] = "unresolved"
    return dict(chosen, quantity=request.quantity, process_trials=trials,
                selected_process=trials[best[-1]] if best else None, process_verified=False)


def _bounds(request: MountPlay) -> dict:
    """Use every site pair. Unknown friction cannot be credited as a locating constraint."""
    def d(x):
        return Decimal(str(x))

    fit = request.fit
    holes, points = request.sites_xy_mm, request.points_xy_mm
    center_error = d(fit.hole_center_mm) + d(fit.body_center_mm)
    insert = (d(fit.hole_mm[0])-d(fit.body_mm[1]))/2 - center_error
    play = (d(fit.hole_mm[1])-d(fit.body_mm[0]))/2
    issues = []
    if insert < d(fit.assembly_margin_mm):
        issues.append("mount_insertion")
    out = dict(basis=fit.basis, issues=issues, sites_xy_mm=holes, insertion_radial_mm=float(insert),
               fit=fit.model_dump(mode="json", exclude_none=True), points=[], production_release=False, purchase_authorized=False, location_verified=False,
               assumptions=["planar_rigid_body", "fixed_hole_correspondence", "round_envelopes_only"],
               pending=["effective_shank", "locator_or_fixture", "clamping_and_load", "physical_refit"])
    if play < 0:
        return dict(out, status="unresolved")
    radius = float(play + center_error)
    pairs = [(i, j, math.dist(a, holes[j])) for i, a in enumerate(holes) for j in range(i+1, len(holes))]
    span = max(length for _, _, length in pairs)
    angle = 2*math.asin(min(1., radius/span))
    out.update(span_mm=span, radial_bound_mm=radius, angle_bound_deg=math.degrees(angle))
    pivot = tuple(math.fsum(x)/len(holes) for x in zip(*holes))
    far = max(math.dist(pivot, a) for a in holes)
    # Two feasible placements in the isolated circular model, with nominal
    # centers and loose diameters. Use opposite rotations, limited to 90 deg.
    theta = 2*math.asin(min(math.sqrt(.5), float(play)/(2*far)))
    out.update(trial_pivot_mm=pivot, trial_angle_deg=math.degrees(theta))
    for point in points:
        distances = [math.dist(point, h) for h in holes]
        # Write the rigid displacement in complex coordinates as D(z)=az+b.
        # Interpolation from two endpoints bounds |D(p)| by the sum of the
        # two endpoint radii weighted by opposite distance / baseline.
        factor, i, j = min(((distances[i]+distances[j])/length, i, j) for i, j, length in pairs)
        upper = float((play + center_error)*d(max(1., factor)) + d(fit.point_error_mm))
        lever = math.dist(point, pivot)
        witness = max(2*float(play), 2*lever*math.sin(theta))
        out["points"].append(dict(xy_mm=point, pair_indices=[i, j], amplification=max(1., factor),
                                  offset_bound_mm=upper, refit_bound_mm=2*upper,
                                  isolated_refit_example_mm=witness))
    worst = max(out["points"], key=lambda row: row["offset_bound_mm"])
    # Invert the same bound before suggesting a different fit or a wider
    # pattern. These limits do not authorize modifying a catalogue part.
    budget = min(d(fit.max_offset_mm), d(fit.max_refit_mm)/2) - d(fit.point_error_mm)
    minimum = center_error + d(fit.assembly_margin_mm)
    maximum = budget/d(worst["amplification"]) - center_error
    out["clearance_budget"] = dict(required_min_radial_mm=float(minimum), allowed_max_radial_mm=float(maximum),
                                   nonempty=maximum >= minimum)
    # Keep axis errors fixed when solving for diameter. Conversely keep both
    # diameter ranges fixed when solving for the single-hole position error.
    min_hole = d(fit.body_mm[1]) + 2*minimum
    max_hole = d(fit.body_mm[0]) + 2*maximum
    min_allowed = max(min_hole, d(fit.hole_mm[0]))
    max_allowed = min(max_hole, d(fit.hole_mm[1]))
    center_limit = d(fit.hole_center_mm) + min(insert-d(fit.assembly_margin_mm), maximum-play)
    out["process_limits"] = dict(
        diameter_window_mm=[float(min_allowed), float(max_allowed)] if max_allowed >= min_allowed else None,
        max_hole_center_mm=float(min(d(fit.hole_center_mm), center_limit)) if center_limit >= 0 else None,
        independent_limits=True)
    if len(holes) == 2:
        out["required_pitch_mm"] = _pitch(holes, points, span, radius, float(budget))
    out.update(offset_bound_mm=worst["offset_bound_mm"], refit_bound_mm=worst["refit_bound_mm"],
               limiting_point_mm=worst["xy_mm"])
    if worst["offset_bound_mm"] > fit.max_offset_mm:
        issues.append("mount_offset_bound")
    if worst["refit_bound_mm"] > fit.max_refit_mm:
        issues.append("mount_refit_bound")
    return dict(out, status="unresolved" if issues else "screened")


def _pitch(holes, points, span, radius, budget):
    """Fixed midpoint and orientation. The sum-of-distances limit is an ellipse."""
    if budget < radius:
        return None
    if not radius:
        return 0.
    (x, y), (u, v) = holes
    dx, dy = (u-x)/span, (v-y)/span
    ratio = radius/budget
    minor = math.sqrt((1-ratio)*(1+ratio))
    pitch = 0.
    for px, py in points:
        a, b = px-(x+u)/2, py-(y+v)/2
        along, across = a*dx+b*dy, b*dx-a*dy
        if not minor and across:
            return None
        pitch = max(pitch, 2*ratio*math.hypot(along, across/minor if minor else 0.))
    return pitch

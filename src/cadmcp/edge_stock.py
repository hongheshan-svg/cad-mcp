"""Single-axis stock allowance trials with fixed hole geometry and unchanged datums."""
import math
from itertools import product
from typing import Literal

from pydantic import Field, model_validator

from .errors import CadError
from .ir import PartSpec
from .ir.common import Strict
from .ir.resolve import face_point, resolve_part
from .ir.transverse_cut import opening_cuts
from .joint_preload import Nonnegative, Positive, Source
from .rules import check_part


class BevelTrial(Strict):
    drop_parameter: Source
    drops_mm: list[Positive] = Field(min_length=1, max_length=64)
    run_shortening_mm: Nonnegative
    drop_deviation_mm: Nonnegative
    radius_growth_mm: Nonnegative
    chamfer_growth_mm: Nonnegative
    thickness_loss_mm: Nonnegative
    min_angle_deg: Positive
    max_angle_deg: Positive
    min_straight_mm: Positive
    min_end_land_mm: Positive

    @model_validator(mode="after")
    def check_range(self):
        if not self.min_angle_deg < self.max_angle_deg < 90:
            raise ValueError("expected increasing bevel angle limits below 90 degrees")
        if len(set(self.drops_mm)) != len(self.drops_mm):
            raise ValueError("bevel drop alternatives must be distinct")
        return self


class CrossCutTrial(Strict):
    parameter: Source
    choices_mm: list[Positive] = Field(min_length=1, max_length=64)
    required_gap_mm: Positive
    cut_advance_mm: Nonnegative
    bevel: BevelTrial | None = None


class EdgeStock(Strict):
    part: PartSpec
    parameter: Source
    axis: Literal["x", "y", "z"]
    choices_mm: list[Positive] = Field(min_length=1, max_length=64)
    required_wall_mm: Positive
    edge_inward_mm: Nonnegative
    hole_shift_mm: Nonnegative
    opening_diameter_growth_mm: Nonnegative
    max_extension_per_end_mm: Nonnegative
    cross_cut: CrossCutTrial | None = None
    basis: Source

    @model_validator(mode="after")
    def check_input(self):
        if type(self.part.parameters.get(self.parameter)) not in (float, int):
            raise ValueError("choose a numeric driving parameter")
        if len(set(self.choices_mm)) != len(self.choices_mm):
            raise ValueError("stock alternatives must be distinct")
        if cut := self.cross_cut:
            if cut.parameter == self.parameter or type(self.part.parameters.get(cut.parameter)) not in (float, int):
                raise ValueError("choose a second numeric driving parameter")
            if len(set(cut.choices_mm)) != len(cut.choices_mm) or len(cut.choices_mm)*len(self.choices_mm) > 256:
                raise ValueError("use distinct cut alternatives and at most 256 combinations")
            if bevel := cut.bevel:
                if (self.axis != "x" or bevel.drop_parameter in (self.parameter, cut.parameter)
                        or type(self.part.parameters.get(bevel.drop_parameter)) not in (float, int)):
                    raise ValueError("full-width bevel trials require X stock and a third numeric drop driver")
                if len(bevel.drops_mm)*len(cut.choices_mm)*len(self.choices_mm) > 256:
                    raise ValueError("use at most 256 bevel combinations")
        return self


def _bounds(p):
    box = p.bbox
    return [(box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax)]


def _measure(p, i, req):
    lo, hi = _bounds(p)[i]
    loss = req.edge_inward_mm + req.hole_shift_mm + req.opening_diameter_growth_mm/2
    rows = []
    for hole in p.holes:
        for inst in hole.instances:
            if inst.normal[i]:
                continue
            u, v, r = hole.capsule(inst)
            a, b = (face_point(hole.face, pt, p.bbox, hole.at) for pt in (u, v))
            wall = min(min(a[i], b[i])-lo, hi-max(a[i], b[i]))-r
            rows.append(dict(target=f"{hole.name}[{inst.index}]", nominal_mm=wall, worst_mm=wall-loss,
                             transverse_cuts=opening_cuts(p, hole, inst)))
    if not rows:
        raise ValueError("no hole openings along the chosen in-plane axis")
    return rows


def _contacts(rows):
    return {(row["target"], cut["pocket"]): cut["projected_gap_mm"]
            for row in rows for cut in row["transverse_cuts"]}


def _bevel_identity(part, run, drop):
    """Bind both drivers to the actual two legs, with the same ends and finishing tools."""
    from .ir.bevel_mass import _bevel

    if not part.bevel_finish_losses_mm3:
        return None
    ends = []
    for pocket in part.pockets:
        z, _, d, u, opposite = _bevel(pocket, part.bbox)
        if abs(d-drop) > 1e-7 or abs(u-run) > 1e-7:
            return None
        ends.append((pocket["name"], z, opposite))
    return ends, [(f["type"], f["size"]) for f in part.finishes]


def _bevel_limits(part, req, run, drop):
    cut = req.cross_cut
    limits = cut.bevel
    sizes = {f["type"]: f["size"] for f in part.finishes}
    r = sizes.get("fillet", 0.) + limits.radius_growth_mm
    c = sizes.get("chamfer", 0.) + limits.chamfer_growth_mm
    u0, u1 = run-limits.run_shortening_mm, run+cut.cut_advance_mm
    d0, d1 = drop-limits.drop_deviation_mm, drop+limits.drop_deviation_mm
    width, thickness, height = part.bbox.size
    if (min(u0, d0) <= 0 or len(part.pockets)*u1 >= height or c > u0
            or 2*c >= width-2*req.edge_inward_mm or d1 >= thickness-limits.thickness_loss_mm):
        return None, ["bevel_envelope"]
    low = math.degrees(math.atan2(d0, u1))
    high = math.degrees(math.atan2(d1, u0))
    # A tangent fillet consumes R*tan(turn/2) along each incident line.
    # Bound the shortest hypotenuse and largest setback independently.
    setback = r*math.tan(math.atan2(u1, d0)/2)
    straight = math.hypot(u0, d0)-setback
    land = thickness-limits.thickness_loss_mm-d1-setback
    reasons = []
    if low < limits.min_angle_deg or high > limits.max_angle_deg:
        reasons.append("bevel_angle")
    if straight < limits.min_straight_mm:
        reasons.append("bevel_straight")
    if land < limits.min_end_land_mm:
        reasons.append("bevel_end_land")
    return dict(angle_deg=math.degrees(math.atan2(drop, run)), angle_range_deg=[low, high],
                setback_upper_mm=setback, straight_lower_mm=straight, end_land_lower_mm=land,
                mass_kg=part.mass_kg), reasons


def plan_edge_stock(req: EdgeStock) -> dict:
    base = resolve_part(req.part)
    if (base.base_type != "extrude" or not base.profile or base.profile.shape != "rect"
            or base.profile.data.get("corner_radius") or base.bosses
            or any(h.at is not None or h.plate_box for h in base.holes)):
        raise ValueError("requires rectangular extruded stock with holes on exterior faces")
    i = "xyz".index(req.axis)
    initial = _bounds(base)
    if req.cross_cut and any(pk["through"] and pk["at"] is not None and pk["profile"].shape == "polygon"
                             for pk in base.pockets):
        raise ValueError("cross-cut screening requires through polygons starting on exterior faces")
    before = _measure(base, i, req)
    cut = req.cross_cut
    original = _contacts(before)
    if cut and not original:
        raise ValueError("no transverse through polygon on the opening plane")
    options = []
    bevel = cut.bevel if cut else None
    diagnostics = {}
    if bevel:
        identity = _bevel_identity(base, req.part.parameters[cut.parameter], req.part.parameters[bevel.drop_parameter])
        if identity is None or {k[1] for k in original} != {pk["name"] for pk in base.pockets}:
            raise ValueError("expected full-width bevels on the opening plane with matching run and drop")
        limits, reasons = _bevel_limits(base, req, req.part.parameters[cut.parameter],
                                         req.part.parameters[bevel.drop_parameter])
        diagnostics["baseline_bevel"] = dict(limits=limits, reasons=reasons,
            minimum_mm=min(x["worst_mm"] for x in before),
            worst_gap_mm=min(original.values())-cut.cut_advance_mm-req.hole_shift_mm-req.opening_diameter_growth_mm/2)
    pairs = product(req.choices_mm, cut.choices_mm if cut else [None], bevel.drops_mm if bevel else [None])
    for index, (value, reach, drop) in enumerate(pairs):
        row = dict(index=index, value_mm=value, reasons=[])
        options.append(row)
        spec = req.part.model_copy(deep=True)
        spec.parameters[req.parameter] = value
        if cut:
            spec.parameters[cut.parameter] = reach
            row["cut_value_mm"] = reach
        if bevel:
            spec.parameters[bevel.drop_parameter] = drop
            row["drop_mm"] = drop
        try:
            p = resolve_part(spec)
            findings = check_part(p)
        except CadError as exc:
            row["reasons"].append("invalid_geometry")
            row["error"] = str(exc)
            continue
        bounds = _bounds(p)
        changes = [initial[i][0]-bounds[i][0], bounds[i][1]-initial[i][1]]
        row.update(extension_mm=changes, span_mm=p.bbox.size[i], findings=findings)
        if p.holes != base.holes:
            row["reasons"].append("hole_geometry_changed")
        if (p.profile.data.get("corner_radius") or any(bounds[j] != initial[j] for j in range(3) if j != i)
                or min(changes) < 0 or max(changes) > req.max_extension_per_end_mm):
            row["reasons"].append("stock_envelope")
        if any(f["severity"] == "error" for f in findings):
            row["reasons"].append("geometry_error")
        if row["reasons"]:
            continue
        if bevel:
            if _bevel_identity(p, reach, drop) != identity:
                row["reasons"].append("bevel_geometry_changed")
                continue
            row["bevel"], reasons = _bevel_limits(p, req, reach, drop)
            row["reasons"].extend(reasons)
            if row["bevel"]:
                row["bevel"]["mass_change_kg"] = p.mass_kg-base.mass_kg
        rows = _measure(p, i, req)
        row.update(openings=rows, minimum_mm=min(x["worst_mm"] for x in rows))
        if row["minimum_mm"] < req.required_wall_mm:
            row["reasons"].append("edge_allowance")
        if cut:
            gaps = _contacts(rows)
            if gaps.keys() != original.keys():
                row["reasons"].append("cross_cut_coverage_changed")
                continue
            loss = cut.cut_advance_mm + req.hole_shift_mm + req.opening_diameter_growth_mm/2
            row.update(projected_gap_mm=min(gaps.values()), worst_gap_mm=min(gaps.values())-loss)
            if row["worst_gap_mm"] < cut.required_gap_mm:
                row["reasons"].append("cross_cut_allowance")

    def rank(row):
        change = abs(row["cut_value_mm"]-req.part.parameters[cut.parameter]) if cut else 0
        delta = abs(row["drop_mm"]-req.part.parameters[bevel.drop_parameter]) if bevel else 0
        return row["span_mm"], change, delta

    best = min((r for r in options if not r["reasons"]), key=rank, default=None)
    patch = {req.parameter: best["value_mm"]} if best else {}
    if best and cut:
        patch[cut.parameter] = best["cut_value_mm"]
    if best and bevel:
        patch[bevel.drop_parameter] = best["drop_mm"]
    return dict(status="trial_only" if best else "no_candidate", basis=req.basis, axis=req.axis,
                baseline=before, options=options, trial=best["index"] if best else None,
                parameter_patch=patch, **diagnostics,
                production_release=False)

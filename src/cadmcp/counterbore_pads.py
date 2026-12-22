"""Screen symmetric counterbore reinforcements without moving the hole row or end faces."""
import math

from pydantic import Field

from .ir import PartSpec
from .ir.common import Strict
from .ir.profile_clearance import plate_clearances
from .ir.resolve import resolve_part
from .joint_preload import Nonnegative, Positive, Source
from .rules import check_part, hole_edge_screen_mm
from .selection_order import screening_only


class CounterborePads(Strict):
    part: PartSpec
    trial_name: Source
    trial_part_no: Source
    required_wall_mm: Positive
    edge_inward_mm: Nonnegative
    hole_shift_mm: Nonnegative
    opening_diameter_growth_mm: Nonnegative
    max_rise_mm: Positive
    max_half_span_mm: Positive
    root_radius_mm: Positive
    increment_mm: float = Field(strict=True, ge=.001, le=100, allow_inf_nan=False)
    basis: Source


def _source(req):
    part = req.part
    if (part.category != "machined" or part.base.type != "extrude" or part.base.profile.shape != "rect"
            or part.cylinder_seat or part.gear or part.casting or part.references or part.datums
            or part.tolerances or part.roughness or part.auto_precision):
        raise ValueError("expected a plain machined rectangle without attached references or tolerances")
    if (req.trial_name.strip().casefold() == part.name.strip().casefold()
            or req.trial_part_no.strip().casefold() == part.part_no.strip().casefold()):
        raise ValueError("give the trial its own file and part number")
    reserved = {"rise", "halfland", "root", "roots"}
    if any(key.casefold() in reserved for key in [*part.parameters, *(f.name for f in part.features)]):
        raise ValueError("trial parameter or feature name already in use")
    base = resolve_part(part)
    if (len(base.holes) != 1 or len(base.finishes) > 1 or len(part.features) != 1+len(base.finishes)
            or base.profile.data["corner_radius"] or part.features[0].feature != "hole"
            or any(f["edges"] != "outer_vertical" or f["type"] != "chamfer" for f in base.finishes)):
        raise ValueError("expected one hole group with optional outer corner chamfers")
    hole, = base.holes
    pattern = part.features[0].pattern
    x0, x1, y0, y1 = base.profile.bbox2d
    if (hole.type != "counterbore" or hole.face != "top" or not hole.through or hole.at is not None
            or not hole.cbore or hole.slot or not pattern or pattern.kind != "grid"
            or not 1 <= len(hole.instances) <= 16 or abs(x0+x1) > 1e-8 or abs(y0+y1) > 1e-8
            or any(abs(site.uv[1]) > 1e-8 for site in hole.instances)):
        raise ValueError("expected a centered plate with one top counterbore row along X at Y=0")
    if any(row["severity"] == "error" for row in check_part(base)):
        raise ValueError("resolve source part errors before planning pads")
    return base, hole


def _trial(req, base, rise, half_land):
    part = req.part
    model = part.model_dump(mode="json")
    model.update(name=req.trial_name, part_no=req.trial_part_no)
    model["properties"].update(Designer="AI", ReviewStatus="仅限复核，禁止投产")
    model["parameters"].update(Rise=rise, HalfLand=half_land, Root=req.root_radius_mm)
    profile = part.base.profile
    t = f"({part.base.thickness})/2"
    x, y = f"({profile.width})/2", f"-({profile.height})/2"
    row = part.features[0].pattern
    order = sorted(range(len(base.holes[0].instances)), key=lambda i: base.holes[0].instances[i].uv[0])
    edge = [("-"+x, y)]
    roots = []
    for i in order:
        center = f"({row.origin[0]})+{i}*({row.dx})"
        left, right = (center+"-HalfLand-Rise", y), (center+"+HalfLand+Rise", y)
        roots.extend([left, right])
        edge.extend([left, (center+"-HalfLand", y+"-Rise"), (center+"+HalfLand", y+"-Rise"), right])
    edge.append((x, y))
    points = edge + [(u, f"-({v})") for u, v in reversed(edge)]
    model["base"]["profile"] = dict(shape="polygon", points=points)
    picks = [(u, v, t) for u, v in roots] + [(u, f"-({v})", t) for u, v in reversed(roots)]
    model["features"].insert(1, dict(feature="fillet", name="Roots", size="Root", edges="points", points=picks))
    if base.finishes:
        corners = [(*points[i], t) for i in (0, len(edge)-1, len(edge), -1)]
        model["features"][-1].update(edges="points", points=corners)
    return PartSpec.model_validate(model)


@screening_only
def plan_counterbore_pads(request: CounterborePads):
    req = CounterborePads.model_validate(request)
    base, hole = _source(req)
    x0, x1, _, half_width = base.profile.bbox2d
    centers = sorted(pt.uv[0] for pt in hole.instances)
    bevel = base.finishes[0]["size"] if base.finishes else 0.
    radius = req.root_radius_mm
    step = req.increment_mm
    run = radius * (math.sqrt(2)-1)
    budget = req.edge_inward_mm + req.hole_shift_mm + req.opening_diameter_growth_mm/2
    required = max(req.required_wall_mm, hole_edge_screen_mm(hole.nominal))
    baseline = half_width - hole.max_dia/2
    report = dict(basis=req.basis, original_side_wall_mm=baseline, required_wall_mm=required,
                  wall_allowance_mm=budget, trial=None, strength_verified=False, assembly_verified=False)
    shortage = required + budget - baseline
    if shortage <= 1e-8:
        return dict(report, status="side_wall_sufficient", reason="side_wall_only")
    # Keep a nonzero 45-degree ramp beyond each root tangency.
    rise = round(step * max(math.ceil((shortage - 1e-9)/step),
                            math.floor((run/math.sqrt(2)+1e-7)/step)+1), 9)
    if rise > req.max_rise_mm + 1e-9:
        return dict(report, status="hold", reason="rise_limit")
    free = min(centers[0]-x0-bevel, x1-centers[-1]-bevel,
               *((b-a)/2 for a, b in zip(centers, centers[1:])))
    limit = min(req.max_half_span_mm, free - 1e-6)
    maximum = math.floor((limit - rise - run + 1e-9) / step)
    if maximum < 1:
        return dict(report, status="hold", reason="span_limit")
    if maximum > 1_000_000:
        raise ValueError("use a coarser grid for the trial half length")

    def evaluate(index):
        land = round(index * step, 9)
        trial = _trial(req, base, rise, land)
        resolved = resolve_part(trial)
        if resolved.holes != base.holes:
            raise ValueError("trial moved or altered the hole group")
        walls = plate_clearances(resolved)
        if len(walls) != len(centers):
            raise ValueError("could not verify the finished perimeter")
        worst = min(row["wall_mm"] for row in walls) - budget
        return trial, resolved, dict(half_land_mm=land, half_span_mm=land+rise+run,
                                     walls=walls, worst_wall_mm=worst, feasible=worst >= required-1e-8)

    # At fixed rise and radius each extra land increment only adds material.
    # Stop before adjacent tangencies or the original end chamfers are reached.
    low, high = 0, maximum
    trial, resolved, best = evaluate(high)
    if not best["feasible"]:
        return dict(report, status="hold", reason="wall_at_span_limit", boundary=best)
    previous = None
    while high-low > 1:
        index = (low+high)//2
        candidate, solid, row = evaluate(index)
        if row["feasible"]:
            trial, resolved, best = candidate, solid, row
            high = index
        else:
            previous = row
            low = index
    findings = check_part(resolved)
    if any(r["severity"] == "error" or r["rule"] in ("R002", "R003") for r in findings):
        return dict(report, status="hold", reason="part_checks", findings=findings)
    report.update(status="trial", trial=trial.model_dump(mode="json"), rise_mm=rise, layout=best,
                  previous=previous, findings=findings, volume_change_mm3=resolved.volume_mm3-base.volume_mm3)
    return report

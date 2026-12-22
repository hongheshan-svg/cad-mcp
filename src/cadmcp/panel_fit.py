"""Derive rectangular panel end allowances from fixed installation envelopes."""
from itertools import combinations
import math

from .ir.assembly_resolve import apply, invert_rigid, matmul, rotate_xyz, translate, world_box
from .ir.profile_clearance import plate_clearances
from .ir.resolve import resolve_part


def _transform(component):
    pose = component.place
    if (component.array or getattr(pose, "mode", None) != "fixed" or pose.align != "CS_Origin"
            or pose.to != "ASM.CS_Origin"):
        raise ValueError("fixed origin placements required")
    return matmul(translate(*pose.offset), rotate_xyz(*pose.rotate))


def _gaps(a, b):
    return (max(a.xmin-b.xmax, b.xmin-a.xmax), max(a.ymin-b.ymax, b.ymin-a.ymax),
            max(a.zmin-b.zmax, b.zmin-a.zmax))


def _sites(part, matrix):
    walls = plate_clearances(part)
    if (not walls or part.profile.shape not in ("rect", "polygon")
            or any(h.type != "simple" or not h.through or h.slot for h in part.holes)):
        raise ValueError("cannot verify hole clearance")
    sites = [apply(matrix, (*row["center_uv_mm"], part.thickness/2)) for row in walls]
    if any(not math.isfinite(x) for site in sites for x in site):
        raise ValueError("nonfinite hole position")
    return sites, min(row["wall_mm"] for row in walls)


def _check_trim(before, after, shift):
    edge = before.bbox.xmin if shift > 0 else before.bbox.xmax
    if (before.thickness != after.thickness or before.profile.shape != after.profile.shape
            or [h.drill for h in before.holes] != [h.drill for h in after.holes]
            or not math.isclose(before.bbox.xmax-before.bbox.xmin-2*abs(shift),
                                after.bbox.xmax-after.bbox.xmin, abs_tol=1e-7)):
        raise ValueError("unexpected change to panel dimensions")
    for (x, y), (u, v) in zip(before.profile.outline, after.profile.outline, strict=True):
        target = x + 2*shift if x == edge else x
        if math.dist((target, y), (u+shift, v)) > 1e-6:
            raise ValueError("trim altered a protected profile point")
    for old, new in zip(before.finishes, after.finishes, strict=True):
        if (old["type"] != "fillet" or old["edges"] != "points" or old["size"] != new["size"]
                or not old["edge_points"]):
            raise ValueError("unsupported panel finish")
        for point, (u, v, w) in zip(old["edge_points"], new["edge_points"], strict=True):
            if math.dist(point, (u+shift, v, w)) > 1e-6:
                raise ValueError("fillet moved")


def fit_panel_ends(parts, assembly, *, adjustable, clearance_mm, tolerance_stack_mm, max_trim_mm, min_wall_mm):
    """Trim only permitted local X ends. Preserve fixed mating holes and the opposite datum.

    Input panels have a grid measured from the lower left and optionally a
    left corner relief. All distances are nominal mm. Envelopes are conservative.
    """
    for value in (clearance_mm, tolerance_stack_mm, max_trim_mm, min_wall_mm):
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("expected nonnegative finite millimeters")
    if min(clearance_mm, max_trim_mm, min_wall_mm) <= 0:
        raise ValueError("positive gap, trim limit and wall required")
    goal = clearance_mm + tolerance_stack_mm
    if not math.isfinite(goal):
        raise ValueError("invalid gap")
    models = [p.model_copy(deep=True) for p in parts]
    result = assembly.model_copy(deep=True)
    components = {c.id: c for c in result.components}
    by_source = {"part:" + p.name: p for p in models}
    if (not isinstance(adjustable, dict) or assembly.parameter_links or assembly.mounting_sites or assembly.insert_sites
            or len(models) != len(by_source) or len(models) != len(components)
            or len(components) != len(result.components)
            or set(by_source) != {c.source for c in components.values()} or len(models) < 2
            or not adjustable or not set(adjustable) <= components.keys()):
        raise ValueError("one fixed instance per panel and known adjustable ends required")
    original = {}
    for key, component in components.items():
        matrix = _transform(component)
        if (any(not math.isfinite(row[3]) for row in matrix[:3])
                or any(x not in (-1, 0, 1) for row in matrix[:3] for x in row[:3])):
            raise ValueError("axis-aligned panels required")
        original[key] = resolve_part(by_source[component.source]), matrix
    changes = []
    for key, end in adjustable.items():
        if end not in ("left", "right"):
            raise ValueError("unknown end")
        panel, matrix = original[key]
        cut = 0.0
        for other, (obstacle, pose) in original.items():
            if key == other:
                continue
            local = world_box(matmul(invert_rigid(matrix), pose), obstacle.bbox)
            if max(_gaps(panel.bbox, local)) >= goal:
                continue
            need = (local.xmax + goal - panel.bbox.xmin if end == "left"
                    else panel.bbox.xmax - local.xmin + goal)
            cut = max(cut, need)
        if cut == 0:
            continue
        _sites(panel, matrix)
        if cut > max_trim_mm:
            raise ValueError(f"{key}: required trim exceeds permitted coverage loss")
        component = components[key]
        spec = by_source[component.source]
        params = spec.parameters
        if not {"Length", "HoleX"} <= params.keys() or params["Length"] <= cut:
            raise ValueError("expected a panel measured from its left edge")
        params["Length"] -= cut
        if end == "left":
            params["HoleX"] -= cut
            if "NotchWidth" in params:
                params["NotchWidth"] -= cut
                if params["NotchWidth"] <= params.get("NotchRadius", 0):
                    raise ValueError("corner relief lost")
        shift = cut/2 if end == "left" else -cut/2
        _check_trim(panel, resolve_part(spec), shift)
        component.place.offset = apply(matrix, (shift, 0, 0))
        changes.append(dict(panel=key, end=end, trim_mm=cut))
    boxes, walls, sites, pairs = {}, {}, {}, []
    for key, component in components.items():
        part, pose = resolve_part(by_source[component.source]), _transform(component)
        before, _ = _sites(*original[key])
        after, wall = _sites(part, pose)
        if len(before) != len(after) or any(math.dist(a, b) > 1e-6 for a, b in zip(before, after)):
            raise ValueError(f"{key}: mounting pattern moved")
        if not math.isfinite(wall) or wall < min_wall_mm:
            raise ValueError(f"{key}: insufficient hole wall")
        sites[key], walls[key] = len(after), wall
        boxes[key] = world_box(pose, part.bbox)
    for a, b in combinations(boxes, 2):
        gap = max(_gaps(boxes[a], boxes[b]))
        if not math.isfinite(gap) or gap <= 0 or gap + 1e-8 < goal:
            raise ValueError(f"{a}/{b}: unresolved envelope conflict")
        pairs.append(dict(panels=[a, b], nominal_axis_gap_mm=gap, residual_mm=gap-tolerance_stack_mm))
    return models, result, dict(changes=changes, pairs=pairs, hole_counts=sites, walls_mm=walls,
                                clearance_mm=clearance_mm, tolerance_stack_mm=tolerance_stack_mm,
                                max_trim_mm=max_trim_mm, min_wall_mm=min_wall_mm,
                                native_verified=False, production_release=False)

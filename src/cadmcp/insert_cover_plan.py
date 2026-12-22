"""Qualify a centered U-notch overlap calculation against proposed assembly geometry."""
from __future__ import annotations

import math

from . import calc
from .insert_plan import check_insert_plan
from .ir.assembly_resolve import SourceInfo, apply, resolve_assembly
from .ir.profile_clearance import segment_distance

_MM = 1e-5
_AXIS = 1e-7


def _mouth(plate):
    """Locate the root of a through slot that reaches exactly one rectangular edge."""
    if (plate.base_type not in ("extrude", "sheet_metal") or not plate.profile
            or plate.profile.shape != "rect" or plate.profile.data.get("corner_radius")
            or plate.bends or plate.bosses or len(plate.pockets) != 1):
        raise ValueError("expected one flat rectangular cover with one through slot")
    cut, = plate.pockets
    if (not cut["through"] or cut["face"] not in ("top", "bottom") or cut["at"] is not None
            or cut["profile"].shape != "slot" or "entry_flare" in cut):
        raise ValueError("expected a plain through U notch")
    slot = cut["profile"].data
    if slot["angle"] % 90:
        raise ValueError("expected a slot parallel to a stock axis")
    axis = int(slot["angle"] % 180 == 90)
    limits = (plate.profile.bbox2d[:2], plate.profile.bbox2d[2:])
    low, high = limits[axis]
    half = slot["width"]/2
    run = (slot["length"]-slot["width"])/2
    root = list(slot["center"])
    a, b = root[axis]-run, root[axis]+run
    if b >= high-1e-8 and low+half < a < high:
        sign, root[axis], inset = 1, a, high-a
    elif a <= low+1e-8 and low < b < high-half:
        sign, root[axis], inset = -1, b, b-low
    else:
        raise ValueError("slot must reach a single edge with straight flanks")
    return limits, axis, sign, root, half, inset


def _cover_dimensions(plate, radius, contact_face):
    limits, axis, sign, root, half, inset = _mouth(plate)
    t = plate.thickness
    across = 1-axis
    front = limits[axis][int(sign > 0)]
    rear = limits[axis][int(sign < 0)]
    clearance = min(root[across]-limits[across][0], limits[across][1]-root[across],
                    abs(root[axis]-rear))
    if clearance <= max(radius, half)+_MM:
        raise ValueError("insert or mouth reaches another stock edge")
    lips, back = {}, 0.
    corner_clearance = clearance
    for finish in plate.finishes:
        if finish["type"] != "fillet":
            raise ValueError("unsupported cover finish")
        r = finish["size"]
        if finish["edges"] == ("bottom_outer" if contact_face == "top" else "top_outer") and not back:
            back = r
            continue
        if finish["edges"] != "points":
            raise ValueError("cover contact face must be flat and sharp")
        for x, y, z in finish["edge_points"]:
            point = (x, y)
            delta = point[across]-root[across]
            if not 0 < z < t:
                raise ValueError("expected a vertical edge")
            if abs(point[axis]-front) <= _MM and abs(abs(delta)-half) <= _MM:
                side = 1 if delta > 0 else -1
                if side in lips:
                    raise ValueError("duplicate lip round")
                lips[side] = r
            elif (not all(any(abs(v-end) <= _MM for end in bounds)
                          for v, bounds in zip(point, limits))
                  or abs(delta)-r <= max(radius, half)+_MM):
                raise ValueError("corner relief may intersect the insert or notch")
            else:
                corner_clearance = min(corner_clearance, abs(delta)-r)
    if lips and (len(lips) != 2 or lips[-1] != lips[1]):
        raise ValueError("both lips must have the same round")
    lip = lips.get(1, 0.)
    if half+lip >= corner_clearance-_MM:
        raise ValueError("mouth round reaches stock boundary")
    edge = root.copy()
    edge[axis] = front
    for hole in plate.holes:
        if hole.face not in ("top", "bottom") or hole.at is not None:
            raise ValueError("unsupported secondary cover drilling")
        for inst in hole.instances:
            a, b, r = hole.capsule(inst)
            if (segment_distance(a, b, root, root) <= r+radius+_MM
                    or segment_distance(a, b, root, edge) <= r+half+lip+_MM):
                raise ValueError("secondary opening may interrupt the cover contact region")
    return root, axis, sign, dict(mouth_width_mm=2*half, mouth_inset_mm=inset, lip_radius_mm=lip,
                                 cover_thickness_mm=t, back_round_mm=back)


def plan_insert_cover(assembly, parts, insert, cover, contact_face, opening, params):
    """Only publish volumes after nominal seating, pose and size checks agree."""
    from .ir.resolve import resolve_part

    if (contact_face not in ("top", "bottom") or len(opening) != 3
            or not math.isclose(math.hypot(*opening), 1., abs_tol=1e-8)):
        raise ValueError("expected a contact face and a unit opening direction")
    models = {p.name: resolve_part(p) for p in parts}
    if len(models) != len(parts) or assembly.parameter_links:
        raise ValueError("expected unique parts and a resolved assembly without pending links")

    def lookup(source):
        if not source.startswith("part:") or source[5:] not in models:
            raise ValueError("expected direct part: references to supplied part specifications")
        p = models[source[5:]]
        return SourceInfo(source, "part", p.part_no, p.title, p.material, p.mass_kg, p.bbox, p.references)

    resolved = resolve_assembly(assembly, lookup)
    if any(not math.isfinite(v) for i in resolved.instances for r in i.transform for v in r):
        raise ValueError("nonfinite assembly transform")
    rows = check_insert_plan(assembly.insert_sites, resolved, models)
    matches = [row for row in rows if row["insert"] == insert]
    if len(matches) != 1 or cover in (insert, matches[0]["seat"]):
        raise ValueError("expected one declared insert and a distinct cover instance")
    row, = matches
    instance = next((i for i in resolved.instances if i.id == cover), None)
    if instance is None:
        raise ValueError("missing cover instance")
    result = dict(status="hold", production_release=False, native_verified=False, insert_site=row,
                  cover=cover, issues=[], calculation=None)
    if row["status"] != "planned":
        result["issues"].append("insert_not_seated_or_unverified")
        return result
    measured = dict(bore_mm=row["bore_diameter_mm"], depth_mm=row["depth_mm"],
                    length_mm=row["length_mm"], insert_mm=row["insert_diameter_mm"])
    from .insert_fit import insert_fit
    insert_fit(params)
    for key, value in measured.items():
        if abs(params[key]-value) > _MM:
            result["issues"].append(key+"_mismatch")
    if result["issues"]:
        return result
    plate = models[instance.source.source[5:]]
    radius = max(row["insert_diameter_mm"], params["insert_mm"]+params["insert_upper_mm"])/2
    root, axis, sign, dims = _cover_dimensions(plate, radius, contact_face)
    dims["end_round_mm"] = row["end_round_mm"]
    transform = instance.transform
    top = contact_face == "top"
    center = apply(transform, (*root, plate.thickness if top else 0.))
    normal = [r[2]*(1 if top else -1) for r in transform[:3]]
    direction = [r[axis]*sign for r in transform[:3]]
    delta = [a-b for a, b in zip(center, row["entry_mm"])]
    gap = -sum(u*v for u, v in zip(delta, row["inward"]))
    offset = math.hypot(*(d+gap*v for d, v in zip(delta, row["inward"])))
    result.update(cover_root_mm=center, opening=direction, contact_normal=normal,
                  axial_gap_mm=gap, radial_offset_mm=offset, dimensions=dims)
    for key, value in dims.items():
        if key in params and abs(params[key]-value) > _MM:
            result["issues"].append(key+"_mismatch")
    if math.dist(normal, row["inward"]) > _AXIS:
        result["issues"].append("contact_face_orientation")
    if math.dist(direction, opening) > _AXIS:
        result["issues"].append("opening_direction")
    if abs(gap) > _MM:
        result["issues"].append("cover_gap" if gap > 0 else "cover_penetration")
    if offset > _MM:
        result["issues"].append("root_offset")
    if result["issues"]:
        return result
    report = calc.run("insert_fit", {**params, **measured, **dims})
    local = report["result"]["cover_centroid_local_mm"]
    centroid = None
    if local is not None:
        centroid = [c+local[1]*u-local[2]*v for c, u, v in zip(center, direction, normal)]
    result.update(status="planned", calculation=report, centroid_assembly_mm=centroid)
    return result

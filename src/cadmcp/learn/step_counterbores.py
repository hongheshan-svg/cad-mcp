"""Recover stepped-hole features separately from unsupported STEP stock geometry."""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations, product
import math

from ..ir.part import Hole
from .step_shoulders import (_EPS, _LIMIT, _drill_tip, _parallel, _parse, _ring, _shell_topology,
                             _vector, measure_step_shoulders)


def _opening(rows, loops, owners, hole, entrance, point, axis):
    """Both half rims must be a single inner loop in the same normal plane."""
    walls = hole["outer_faces" if entrance else "inner_faces"]
    arcs = []
    adjacent = set()
    for wall in walls:
        if len(loops[wall]) != 1 or len(loops[wall][0]) != 4:
            return None
        rim = [e for e in loops[wall][0] if rows[rows[e][1][-1]][0] == b"CIRCLE"
               and hole["shoulder_face"] not in owners[e]]
        if len(rim) != 1 or len(owners[rim[0]]) != 2:
            return None
        adjacent.update(owners[rim[0]]-{wall})
        arcs.extend(rim)
    ring = _ring(rows, arcs)
    if not ring or len(adjacent) != 1:
        return None
    face, = adjacent
    surface = rows[face][1][-1]
    if rows[surface][0] != b"PLANE" or len(loops[face]) < 2:
        return None
    if any(rows[b][0] == b"FACE_OUTER_BOUND" and set(loop) == set(arcs)
           for b, loop in zip(rows[face][1][:-1], loops[face], strict=True)):
        return None
    placement, = rows[surface][1]
    origin, normal, _ = rows[placement][1]
    n = _vector(rows, normal, b"DIRECTION")
    outward = n if rows[face][2].endswith(b",.T.)") else tuple(-v for v in n)
    diameter = hole["seat_diameter_mm" if entrance else "bore_diameter_mm"]
    if (not _parallel(n, ring[1]) or not _parallel(n, tuple(int(i == axis) for i in range(3))) or math.dist(ring[0], point) > _EPS
            or abs(2*ring[2]-diameter) > _EPS
            or (point[axis]-hole["shoulder_mm"][axis])*outward[axis] <= 0
            or abs(_vector(rows, origin, b"CARTESIAN_POINT")[axis]-point[axis]) > _EPS
            or sum(set(loop) == set(arcs) for loop in loops[face]) != 1):
        return None
    return face


def _spans(site):
    for name, a, b, diameter in (("seat", "entry_mm", "shoulder_mm", "seat_diameter_mm"),
                                ("pilot", "shoulder_mm", "exit_mm", "bore_diameter_mm")):
        i = site["axis"]
        yield name, site["entry_mm"], i, sorted((site[a][i], site[b][i])), site[diameter]/2

    if "drill_point" in site:
        # A circumscribed cylinder covers the entire point, including its apex.
        i = site["axis"]
        span = sorted((site["exit_mm"][i], site["drill_point"]["apex_mm"][i]))
        yield "tip", site["entry_mm"], i, span, site["bore_diameter_mm"]/2


def _separation(first, second):
    """Distance lower bound for two finite perpendicular or parallel cylinders."""
    _, p, i, (a, b), r = first
    _, q, j, (c, d), s = second
    if i == j:
        radial = math.hypot(*(p[k]-q[k] for k in range(3) if k != i))-r-s
        return math.hypot(max(0., radial), max(0., c-b, a-d))
    # Enclosing capsules and bounding boxes give independent lower bounds.
    dx, dy, dz = max(0., a-q[i], q[i]-b), max(0., c-p[j], p[j]-d), abs(p[3-i-j]-q[3-i-j])
    return max(math.hypot(dx, dy, dz)-r-s,
               math.hypot(max(0., dx-s), max(0., dy-r), max(0., dz-r-s)))


def _chains(sites):
    """Join only reciprocal, contiguous steps ending in one verified conical tip."""
    lookup = {site["shoulder_face"]: site for site in sites}
    chains = []
    for root in sites:
        if "previous_shoulder" in root or "next_shoulder" not in root:
            continue
        chain = [root]
        while "next_shoulder" in chain[-1] and len(chain) <= 16:
            first = chain[-1]
            second = lookup[first["next_shoulder"]]
            if (second in chain or second.get("previous_shoulder") != first["shoulder_face"]
                    or second["entry_plane"] != first["shoulder_face"]
                    or first["face"] != second["face"] or first["termination"] != "next_shoulder"
                    or first["exit_plane"] not in (None, second["shoulder_face"])
                    or "local_exit" not in first["issues"]
                    or set(first["issues"])-{"exit_rim_unverified", "local_exit"}
                    or math.dist(first["exit_mm"], second["shoulder_mm"]) > _EPS
                    or math.dist(first["shoulder_mm"], second["entry_mm"]) > _EPS
                    or abs(first["bore_diameter_mm"]-second["seat_diameter_mm"]) > _EPS):
                break
            chain.append(second)
        last = chain[-1]
        if len(chain) < 2 or last["termination"] != "drill_point" or last["issues"]:
            continue
        axis = root["axis"]
        p = root["entry_mm"]
        if any(math.hypot(*(s[k][i]-p[i] for i in range(3) if i != axis)) > _EPS
               for s in chain for k in ("entry_mm", "shoulder_mm", "exit_mm")):
            continue
        dims = [(round(s["seat_diameter_mm"], 6), round(math.dist(p, s["shoulder_mm"]), 6))
                for s in chain]
        end = round(math.dist(p, last["exit_mm"]), 6)
        if not all(d > d2 > 0 and 0 < h < h2 for (d, h), (d2, h2) in zip(
                dims, dims[1:]+[(round(last["bore_diameter_mm"], 6), end)])):
            continue
        chains.append(dict(shoulders=[s["shoulder_face"] for s in chain], intermediate=dims[1:],
                           straight_depth_mm=end, drill_point=last["drill_point"],
                           bore_diameter_mm=last["bore_diameter_mm"]))
    return chains


def extract_counterbores(path):
    with path.open("rb") as stream:
        data = stream.read(_LIMIT+1)
    return counterbores_from_bytes(data)


def counterbores_from_bytes(data):
    report = measure_step_shoulders(data)
    if len(report["candidates"]) > 128 or report["excluded_void_shells"]:
        raise ValueError("expected up to 128 stepped holes without internal shells")
    rows, _ = _parse(data)
    loops, owners, _ = _shell_topology(rows, report["outer_shell"])
    bounds = report["frame"]["observed_bounds_mm"]
    z0 = bounds[2][0]
    sites, unresolved = [], []
    for h in report["candidates"]:
        ident = h["shoulder_face"]
        if len(h["entries_mm"]) != 1 or len(h["exits_mm"]) != 1:
            unresolved.append(dict(shoulder_face=ident, issue="interrupted_wall"))
            continue
        p, q = h["entries_mm"][0], h["exits_mm"][0]
        axis = max(range(3), key=lambda i: abs(p[i]-q[i]))
        if (any(max(abs(p[i]-q[i]), abs(p[i]-h["shoulder_mm"][i])) > _EPS for i in range(3) if i != axis)
                or not min(p[axis], q[axis]) < h["shoulder_mm"][axis] < max(p[axis], q[axis])):
            unresolved.append(dict(shoulder_face=ident, issue="non_axial"))
            continue
        positive = p[axis] > q[axis]
        face = (("left", "right"), ("front", "back"), ("bottom", "top"))[axis][positive]
        site = dict(shoulder_face=ident, axis=axis, face=face, entry_mm=p, exit_mm=q,
                    shoulder_mm=h["shoulder_mm"], seat_diameter_mm=h["seat_diameter_mm"],
                    bore_diameter_mm=h["bore_diameter_mm"], seat_depth_mm=h["observed_depths_mm"][0],
                    issues=[])
        for key, start, point in (("entry", True, p), ("exit", False, q)):
            plane = _opening(rows, loops, owners, h, start, point, axis)
            site[key+"_plane"] = plane
            if plane is None:
                site["issues"].append(key+"_rim_unverified")
        tip = None
        if site["exit_plane"] is None:
            tip = _drill_tip(rows, loops, owners, h, report["length_binding"]["context"])
        if tip:
            site["issues"].remove("exit_rim_unverified")
            site.update(termination="drill_point", drill_point=tip, straight_depth_mm=math.dist(p, q))
            margin = (tip["apex_mm"][axis]-bounds[axis][not positive])*(1 if positive else -1)
            if margin <= _EPS:
                site["issues"].append("tip_outside_bounds")
        elif abs(q[axis]-bounds[axis][not positive]) > _EPS:
            site["issues"].append("local_exit")
            site["termination"] = "local_plane" if site["exit_plane"] else "unverified"
        else:
            site["termination"] = "outer_plane" if site["exit_plane"] else "unverified"
        sites.append(site)

    # A shared wall between two shoulder candidates is not a free exit.
    by_id = {h["shoulder_face"]: h for h in report["candidates"]}
    for a, b in combinations(sites, 2):
        ha, hb = by_id[a["shoulder_face"]], by_id[b["shoulder_face"]]
        if (set(ha["inner_faces"]) == set(hb["inner_faces"])
                and math.dist(a["exit_mm"], b["shoulder_mm"]) < _EPS
                and math.dist(b["exit_mm"], a["shoulder_mm"]) < _EPS):
            for site, peer in ((a, b), (b, a)):
                site.update(termination="shared_pilot", peer_shoulder=peer["shoulder_face"])
        for first, second in ((a, b), (b, a)):
            if (set(by_id[first["shoulder_face"]]["inner_faces"]) ==
                    set(by_id[second["shoulder_face"]]["outer_faces"])):
                first.update(termination="next_shoulder", next_shoulder=second["shoulder_face"])
                second["previous_shoulder"] = first["shoulder_face"]

    chains = _chains(sites)
    membership = {key: i for i, chain in enumerate(chains) for key in chain["shoulders"]}
    nearest = None
    conflicts = []
    for a, b in combinations(sites, 2):
        # Separate shoulders on the same verified axis share a physical wall.
        # Still screen every span, including intermediate ones, against other holes.
        if a["shoulder_face"] in membership and membership[a["shoulder_face"]] == membership.get(b["shoulder_face"]):
            continue
        distance, first, second = min((_separation(x, y), x[0], y[0])
                                      for x, y in product(_spans(a), _spans(b)))
        pair = dict(shoulders=[a["shoulder_face"], b["shoulder_face"]], spans=[first, second],
                    lower_bound_mm=distance)
        if nearest is None or distance < nearest["lower_bound_mm"]:
            nearest = pair
        if distance <= _EPS:
            conflicts.append(pair)
            for site in (a, b):
                if "separation_unverified" not in site["issues"]:
                    site["issues"].append("separation_unverified")

    groups = defaultdict(list)
    by_site = {s["shoulder_face"]: s for s in sites}
    for site in sites:
        intermediate = ()
        if site["shoulder_face"] in membership:
            chain = chains[membership[site["shoulder_face"]]]
            if chain["shoulders"][0] != site["shoulder_face"]:
                continue
            if any("separation_unverified" in by_site[k]["issues"] for k in chain["shoulders"]):
                chain["issues"] = ["separation_unverified"]
                continue
            for k in chain["shoulders"]:
                by_site[k].update(chain_root=site["shoulder_face"], issues=[])
            intermediate = tuple(chain["intermediate"])
            site = {**site, **chain}
        if site["issues"]:
            continue
        i = site["axis"]
        p = site["entry_mm"]
        values = [round(p[0], 6), round(p[1], 6), round(p[2]-z0, 6)]
        at = values.pop(i)
        dims = tuple(round(site[k], 6) for k in ("bore_diameter_mm", "seat_diameter_mm", "seat_depth_mm"))
        straight = round(site.get("straight_depth_mm", 0.), 6)
        angle = 0.
        if "drill_point" in site:
            angle = round(site["drill_point"]["angle_deg"], 8)
            if not 0 < angle < 180 or not 0 < dims[2] < straight or not 0 < dims[0] < dims[1]:
                site["issues"].append("rounded_dimensions_invalid")
                continue
        groups[(site["face"], at, *dims, straight, angle, intermediate)].append((tuple(values), site))
    features = []
    ordered = sorted(groups.items(), key=lambda item: (bool(item[0][-2]), item[0]))
    for (face, at, drill, seat, depth, straight, angle, intermediate), items in ordered:
        name = f"StepSeat{len(features)+1}"
        positions = []
        for uv, site in sorted(items, key=lambda item: item[0]):
            for key in site.get("shoulders", [site["shoulder_face"]]):
                by_site[key].update(feature=name, index=len(positions))
            positions.append(uv)
        options = dict(depth=straight, drill_point_angle=angle) if angle else dict(depth="through")
        recess = dict(diameter=seat, depth=depth)
        if intermediate:
            recess["intermediate"] = [dict(diameter=d, depth=h) for d, h in intermediate]
        feature = Hole(name=name, type="counterbore", face=face, at=at, size=drill, **options,
                       counterbore=recess, positions=positions)
        features.append(feature.model_dump(mode="json", exclude_none=True, exclude_unset=True) | {"feature": "hole"})
    return dict(status="hold", scope="stepped_holes_only", step_sha256=report["sha256"],
                production_release=False, native_verified=False, source_z_offset_mm=z0,
                observed_bounds_mm=bounds, sites=sites, unresolved=unresolved, features=features, chains=chains,
                nearest_lower_bound=nearest, conflicts=conflicts,
                excluded_open_shells=report["excluded_open_shells"])

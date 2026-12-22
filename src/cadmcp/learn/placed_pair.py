"""Reconstruct just the requested two parts of a saved static installation."""
import math
from itertools import combinations
from pathlib import Path

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.common import Strict
from .layout_neighbors import _valid
from .occurrences import installed_occurrences


class PlacedMember(Strict):
    instance: Label
    file: Label
    export: RouteExport | None = None


class PlacedPair(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    members: tuple[PlacedMember, PlacedMember]


def resolve_pair(q, snapshot):
    root, occurrences = installed_occurrences(q, snapshot)
    if snapshot.get("file", root) != root or q.members[0].instance == q.members[1].instance:
        raise ValueError("require two distinct occurrences in the captured assembly")
    members = []
    for m in q.members:
        if m.instance not in occurrences:
            raise ValueError("unknown instance path")
        f, cfg, matrix = occurrences[m.instance]
        boxes = snapshot.get("part_bounds_mm", {}).get(m.instance)
        if (Path(f).suffix.lower() != ".sldprt" or not isinstance(boxes, list)
                or not 1 <= len(boxes) <= 64 or not all(_valid(b) for b in boxes)):
            raise ValueError("require active parts with complete solid bounds")
        if m.export and (m.export.native_sha256, m.export.configuration) != (snapshot["native_sha256"][f], cfg):
            raise ValueError("STEP export does not match captured component")
        members.append(dict(instance=m.instance, sha256=snapshot["native_sha256"][f],
                            configuration=cfg, matrix_mm=matrix, boxes_mm=boxes))
    if math.prod(len(m["boxes_mm"]) for m in members) > 256:
        raise ValueError("limit temporary solid measurement to 256 body pairs")
    return members


def bind_export(member, export, load):
    """Retain STEP volume order independently of native body order."""
    from .step_leaf import _measure
    from .step_pair import _bounds, _mounted

    solids = []
    result = _measure(len(member["boxes_mm"]), load(export), _capture=solids)
    boxes, placed = [], []
    for body in solids:
        placed.append(_mounted(body, member["matrix_mm"][:3]))
        lo, hi = _bounds(placed[-1])
        boxes.append([*lo, *hi])
    check_extents(member["boxes_mm"], boxes)
    member["step"] = dict(sha256=export.sha256, boxes_mm=boxes, volumes_mm3=result["body_volumes_mm3"])
    return placed


def check_extents(expected, observed):
    """SW enumeration order is not a body identifier. Require a complete matching."""
    if len(observed) != len(expected) or not all(_valid(b) for b in observed):
        raise ValueError("invalid temporary body inventory")
    match = {}

    def assign(i, visited):
        for j, box in enumerate(expected):
            if j in visited or math.dist(observed[i], box) > .001:
                continue
            visited.add(j)
            if j not in match or assign(match[j], visited):
                match[j] = i
                return True
        return False

    if not all(assign(i, set()) for i in range(len(observed))):
        raise ValueError("temporary solid bounds differ from installed occurrence")


def _dot(a, b):
    return math.fsum(x*y for x, y in zip(a, b, strict=True))


def _minus(a, b):
    return [x-y for x, y in zip(a, b, strict=True)]


def _closest(points):
    """Closest point to zero among vertices, segments and triangular faces."""
    options = [(p, [p]) for p in points]
    for a, b in combinations(points, 2):
        v = _minus(b, a)
        length2 = _dot(v, v)
        if length2 and 0 < (t := -_dot(a, v)/length2) < 1:
            options.append(([x+t*y for x, y in zip(a, v)], [a, b]))
    for a, b, c in combinations(points, 3):
        u, v = _minus(b, a), _minus(c, a)
        uu, vv, uv = _dot(u, u), _dot(v, v), _dot(u, v)
        det = uu*vv-uv*uv
        if det <= 1e-14*uu*vv:
            continue
        s = (_dot(a, v)*uv-_dot(a, u)*vv)/det
        t = (_dot(a, u)*uv-_dot(a, v)*uu)/det
        if s > 0 and t > 0 and s+t < 1:
            options.append(([x+s*y+t*z for x, y, z in zip(a, u, v)], [a, b, c]))
    return min(options, key=lambda entry: _dot(entry[0], entry[0]))


def separating_plane(boxes, extreme):
    """Try support directions. Only a measured positive projection gap is evidence."""
    a, b = boxes
    direction = [(b[i]+b[i+3]-a[i]-a[i+3])/2 for i in range(3)]
    active = []
    for iteration in range(20):
        length = math.hypot(*direction)
        if length < 1e-9:
            break
        axis = [x/length for x in direction]
        left, right = extreme(0, axis), extreme(1, [-x for x in axis])
        for box, point in zip(boxes, (left, right)):
            if len(point) != 3 or any(not box[k]-1e-6 <= x <= box[k+3]+1e-6 for k, x in enumerate(point)):
                raise ValueError("support point outside body bounds")
        span = _minus(right, left)
        gap = _dot(axis, span)
        if gap > 1e-6:
            return dict(axis=axis, points_mm=[left, right], lower_bound_mm=gap, trials=iteration+1)
        if span in active:
            break
        direction, active = _closest([*active, span])
    return None


def _step_region(orders, a, b):
    """Use analytical faces and a solid comparison to distinguish a full annulus."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from .step_access import _cylinder
    from .step_pair import ConflictingZero, _overlap, _volume_center
    from .step_sections import _compare_solid

    try:
        volume, shape = _overlap(a, b)
    except ConflictingZero as exc:
        return dict(status="conflicting_zero", witness=exc.witness)
    if not volume:
        return dict(status="step_zero")
    _, center = _volume_center(shape)
    evidence = dict(status="step_positive", volume_mm3=volume, centroid_mm=center)
    for order in orders:
        if len(order["regions"]) != 1:
            return evidence
        region, = order["regions"]
        if (not math.isclose(region["volume_mm3"], volume, rel_tol=1e-6)
                or math.dist(region["centroid_mm"], center) > .001):
            return evidence

    walls, ends = [], []
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        surface = BRepAdaptor_Surface(TopoDS.Face(explorer.Current()))
        if surface.GetType() == GeomAbs_Cylinder:
            walls.append(surface.Cylinder())
        elif surface.GetType() == GeomAbs_Plane:
            ends.append(surface.Plane())
        else:
            return evidence
        explorer.Next()
    if len(ends) != 2 or not 2 <= len(walls) <= 4:
        return evidence
    point = walls[0].Location().Coord()
    axis = walls[0].Axis().Direction().Coord()
    if any(abs(_dot(axis, face.Axis().Direction().Coord())) < 1-1e-10 for face in walls+ends):
        return evidence
    low, high = sorted(_dot(axis, _minus(f.Location().Coord(), point)) for f in ends)
    radii = [c.Radius() for c in walls]
    inner, outer = min(radii), max(radii)
    if outer-inner < 1e-5 or high-low < 1e-5:
        return evidence
    ring = BRepAlgoAPI_Cut(_cylinder(point, axis, outer, low, high),
                           _cylinder(point, axis, inner, low-1, high+1))
    if ring.IsDone() and (comparison := _compare_solid(shape, ring.Shape()))["matched"]:
        evidence["annulus"] = dict(outer_mm=outer*2, bore_mm=inner*2, length_mm=high-low,
                                   comparison=comparison, thread_verified=False)
    return evidence


def assess_pair(members, result, placed=None):
    for member, bodies in zip(members, result["bodies"], strict=True):
        check_extents(member["boxes_mm"], [b["bounds_mm"] for b in bodies])
        if "step" in member:
            boxes = member["step"]["boxes_mm"]
            check_extents(boxes, [b["bounds_mm"] for b in bodies])
            volumes = member["step"]["volumes_mm3"]
            for body in bodies:
                indices = [i for i, box in enumerate(boxes) if math.dist(box, body["bounds_mm"]) <= .001]
                # The index is local to this import. Spatially distinct copies of
                # the same nut can tie in volume but still be matched by position.
                if (len(indices) == 1
                        and sum(math.dist(boxes[indices[0]], b["bounds_mm"]) <= .001 for b in bodies) == 1):
                    body["step_index"] = indices[0]+1
                    body["step_volume_tied"] = sum(math.isclose(v, volumes[indices[0]], rel_tol=1e-9)
                                                   for v in volumes) > 1
                else:
                    body["step_index"] = None
                    body.pop("step_volume_tied", None)
    expected = {(i, j) for i in range(len(result["bodies"][0])) for j in range(len(result["bodies"][1]))}
    positive = []
    unresolved = []
    spread = []
    for row in result["pairs"]:
        i, j = row["indices"]
        if (i, j) not in expected:
            raise ValueError("duplicate or unknown body pair")
        expected.remove((i, j))
        a, b = [group[k]["bounds_mm"] for group, k in zip(result["bodies"], (i, j))]
        if row.get("separated_by_box"):
            if not any(max(a[k], b[k])-min(a[k+3], b[k+3]) > 1e-6 for k in range(3)):
                raise ValueError("unproven bounding box separation")
            continue
        volumes = []
        if len(row["orders"]) != 2:
            raise ValueError("require both kernel operand orders")
        for trial in row["orders"]:
            if "error" in trial:
                continue
            values = [r["volume_mm3"] for r in trial["regions"]]
            if any(not math.isfinite(v) or v < 0 for v in values):
                raise ValueError("invalid native intersection volume")
            volumes.append(math.fsum(values))
        if not volumes and row.get("separation"):
            evidence = row["separation"]
            axis = evidence["axis"]
            p, q = evidence["points_mm"]
            gap = _dot(axis, _minus(q, p))
            if (len(axis) != 3 or not math.isclose(math.hypot(*axis), 1.) or not gap > 1e-6
                    or not math.isclose(gap, evidence["lower_bound_mm"])
                    or any(not box[k]-1e-6 <= v <= box[k+3]+1e-6
                           for box, point in ((a, p), (b, q)) for k, v in enumerate(point))):
                raise ValueError("invalid separating plane evidence")
            continue
        if len(volumes) != 2 or (volumes[0] > 0) != (volumes[1] > 0):
            unresolved.append([i, j])
        elif volumes[0] > 0:
            positive.append(dict(indices=[i, j], volumes_mm3=volumes))
            if not math.isclose(*volumes, rel_tol=1e-5, abs_tol=1e-8):
                spread.append([i, j])
            if placed and all(placed):
                indices = [group[k]["step_index"] for group, k in zip(result["bodies"], (i, j))]
                if all(indices):
                    try:
                        positive[-1]["step_region"] = _step_region(
                            row["orders"], *(solids[k-1] for solids, k in zip(placed, indices)))
                    except (RuntimeError, ValueError, ArithmeticError) as exc:
                        positive[-1]["step_region"] = dict(status="unresolved", reason=str(exc))
    if expected:
        raise ValueError("missing body pairs")
    return dict(status="incomplete" if unresolved else "overlap" if positive else "no_positive_volume",
                positive=positive, unresolved=unresolved, volume_disagreement=spread, members=members, native=result,
                scope="temporary_part_solids_at_captured_pose", assembly_features_verified=False,
                clearance_verified=False, production_release=False, motion_authorized=False)

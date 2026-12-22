"""Screen hollow, square-cut member candidates in a STEP definition's local axes."""
import math

from .locator_walls import _items
from .pad_support import _area
from .step_pair import _bounds


def _end(face, axis):
    from OCP.TopAbs import TopAbs_WIRE

    transverse = [i for i in range(3) if i != axis]
    loops = []
    for wire in _items(face, TopAbs_WIRE, "Wire"):
        low, high = _bounds(wire)
        loops.append(tuple((low[i], high[i]) for i in transverse))
    return _area(face), sorted(loops)


def _side_bands(solid, axis, lo, hi):
    """Match exterior and interior circular rims to the same inward cylinder faces."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED, TopAbs_WIRE

    from .locator_walls import _profile

    tol = 1e-5
    walls = []
    rims = []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() == GeomAbs_Cylinder:
            cylinder = surf.Cylinder()
            if face.Orientation() != (TopAbs_REVERSED if cylinder.Position().Direct() else TopAbs_FORWARD):
                continue
            direction = cylinder.Axis().Direction().Coord()
            normal = max(range(3), key=lambda i: abs(direction[i]))
            if normal == axis or any(abs(direction[i]) > 1e-9 for i in range(3) if i != normal):
                continue
            walls.append((face, normal, cylinder, list(_items(face, TopAbs_EDGE, "Edge"))))
        elif surf.GetType() == GeomAbs_Plane:
            plane = surf.Plane()
            direction = plane.Axis().Direction().Coord()
            normal = max(range(3), key=lambda i: abs(direction[i]))
            if normal == axis or any(abs(direction[i]) > 1e-9 for i in range(3) if i != normal):
                continue
            outer = BRepTools.OuterWire_s(face)
            for wire in _items(face, TopAbs_WIRE, "Wire"):
                if wire.IsSame(outer):
                    continue
                profile = _profile(wire)
                if profile and profile["kind"] == "round":
                    rims.append((normal, profile, list(_items(wire, TopAbs_EDGE, "Edge"))))

    def adjacent(normal, profile, edges):
        hits = set()
        for edge in edges:
            matches = [i for i, (_, n, c, boundary) in enumerate(walls)
                       if normal == n and abs(2*c.Radius()-profile["width_mm"]) < tol
                       and any(edge.IsSame(e) for e in boundary)]
            if len(matches) != 1:
                return ()
            hits.add(matches[0])
        return tuple(sorted(hits))

    paired = {}
    for normal, profile, edges in rims:
        group = adjacent(normal, profile, edges)
        if group:
            paired.setdefault(group, []).append(profile)
    bands = []
    used = set()
    for group, pair in paired.items():
        if len(pair) != 2:
            continue
        normal = walls[group[0]][1]
        centers = [p["center_mm"] for p in pair]
        offsets = [c[normal] for c in centers]
        outside = [(j, sign) for j, v in enumerate(offsets) for sign, bound in (("-", lo), ("+", hi))
                   if abs(v-bound[normal]) < tol]
        if len(outside) != 1:
            continue
        j, sign = outside[0]
        center = centers[j]
        depth = abs(offsets[1]-offsets[0])
        diameter = pair[j]["width_mm"]
        if depth <= tol or any(abs(a-b) > tol for i, (a, b) in enumerate(zip(*centers)) if i != normal):
            continue
        area = 0.
        for i in group:
            face, _, cylinder, _ = walls[i]
            origin = cylinder.Location().Coord()
            low, high = _bounds(face)
            if (abs(low[normal]-min(offsets)) > tol or abs(high[normal]-max(offsets)) > tol
                    or any(abs(v-origin[k]) > tol for k, v in enumerate(center) if k != normal)):
                break
            area += _area(face)
        else:
            if math.isclose(area, math.pi*diameter*depth, rel_tol=1e-7, abs_tol=1e-6):
                used.update(group)
                bands.append(dict(side=sign+"xyz"[normal], diameter_mm=diameter, span_mm=depth,
                                  mouth_mm=center, station_mm=center[axis]-lo[axis]))
    # Keep disconnected portions separate from fully bounded cylinders. The
    # interval encloses projected patches and must never be used as drill depth.
    fragments = {}
    for i, (face, normal, cylinder, _) in enumerate(walls):
        if i in used:
            continue
        origin = cylinder.Location().Coord()
        diameter = cylinder.Radius()*2
        low, high = _bounds(face)
        point = list(origin)
        point[normal] = lo[normal]
        key = (normal, *(round(v, 6) for v in point), round(diameter, 6))
        fragment = fragments.setdefault(key, dict(normal="xyz"[normal], diameter_mm=diameter,
            axis_point_mm=point, station_mm=point[axis]-lo[axis], min_mm=low[normal],
            max_mm=high[normal], faces=0, area_mm2=0.))
        fragment["faces"] += 1
        fragment["area_mm2"] += _area(face)
        fragment["min_mm"] = min(fragment["min_mm"], low[normal])
        fragment["max_mm"] = max(fragment["max_mm"], high[normal])
    bands.sort(key=lambda b: (b["station_mm"], b["side"], b["mouth_mm"]))
    return bands, [fragments[k] for k in sorted(fragments)]


def screen_member(solid, volume):
    """Report only geometric evidence. An axial screen does not establish a stock code."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE

    lo, hi = _bounds(solid)
    sizes = [b-a for a, b in zip(lo, hi)]
    axis = sizes.index(max(sizes))
    length = sizes[axis]
    widths = [s for i, s in enumerate(sizes) if i != axis]
    if length <= max(widths) + 1e-5:
        return None
    ends = [[], []]
    side_review = False
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Plane:
            plane = surface.Plane()
            component = abs(plane.Axis().Direction().Coord()[axis])
            if component < 1e-9:
                continue
            if abs(component - 1) < 1e-12:
                offset = plane.Location().Coord()[axis]
                if abs(offset - lo[axis]) < 1e-5:
                    ends[0].append(face)
                    continue
                if abs(offset - hi[axis]) < 1e-5:
                    ends[1].append(face)
                    continue
        elif surface.GetType() == GeomAbs_Cylinder:
            if abs(surface.Cylinder().Axis().Direction().Coord()[axis]) > 1 - 1e-12:
                continue
        side_review = True
    if not all(len(faces) == 1 for faces in ends):
        return None
    area, first = _end(ends[0][0], axis)
    other, last = _end(ends[1][0], axis)
    if (len(first) < 2 or len(first) != len(last) or not math.isclose(area, other, rel_tol=1e-7)
            or any(abs(a-b) > 1e-5 for u, v in zip(first, last) for x, y in zip(u, v) for a, b in zip(x, y))):
        return None
    if any(abs(max(w[i][1] - w[i][0] for w in first) - width) > 1e-5 for i, width in enumerate(widths)):
        return None
    delta = area*length - volume
    # Bounding-box offsets are not a wall thickness for arbitrary profiles.
    margins = None
    if len(first) == 2:
        margins = [abs(x-y) for a, b in zip(*first) for x, y in zip(a, b)]
    review = side_review or not math.isclose(area*length, volume, rel_tol=1e-7)
    bands, fragments = _side_bands(solid, axis, lo, hi) if review else ([], [])
    return dict(cylinder_fragments=fragments, side_bands=bands, axis="xyz"[axis], center_mm=[(a+b)/2 for a, b in zip(lo, hi)], end_margins_mm=margins,
                length_mm=length, section_mm=widths, end_area_mm2=area,
                inner_loops=len(first)-1, volume_delta_mm3=delta,
                requires_feature_review=review)

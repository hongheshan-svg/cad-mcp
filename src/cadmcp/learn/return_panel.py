"""Review a single XY cover with four twice-bent edges. All coordinates in mm."""
import math
from collections import defaultdict
from dataclasses import dataclass

from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepGProp import BRepGProp
from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cylinder, GeomAbs_Line, GeomAbs_Plane
from OCP.GProp import GProp_GProps
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED

from ..return_panel import compare_cutlist
from .locator_walls import _items
from .pad_support import _area
from .step_pair import _bounds, _read, _volume

_EPS = 1e-5
_QUARTER = math.pi / 2


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _close(a, b):
    return abs(a - b) < _EPS


@dataclass(frozen=True)
class Fold:
    axis: int  # transverse coordinate, perpendicular to the bend line
    sign: int
    rear: bool

    @property
    def name(self):
        return ("+" if self.sign > 0 else "-") + "XY"[self.axis]


def _bends(faces, bounds):
    pairs = defaultdict(dict)
    low, high = bounds
    for i, face in enumerate(faces):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Cylinder:
            continue
        cylinder = surf.Cylinder()
        tangent = max(range(3), key=lambda j: abs(cylinder.Axis().Direction().Coord()[j]))
        if tangent == 2 or abs(cylinder.Axis().Direction().Coord()[tangent]) < 1 - 1e-12:
            continue
        if not _close(surf.LastUParameter() - surf.FirstUParameter(), _QUARTER):
            continue
        a = 1 - tangent
        center = cylinder.Location().Coord()
        sign = 1 if center[a] > (low[a] + high[a])/2 else -1
        rear = center[2] > (low[2] + high[2])/2
        outer = sign * (bounds[sign > 0][a] - center[a])
        if not _close(outer, abs(bounds[rear][2] - center[2])):
            continue
        r = cylinder.Radius()
        inside = face.Orientation() == TopAbs_REVERSED
        if not inside and not _close(outer, r):
            continue
        pair = pairs[Fold(a, sign, rear)]
        _require(inside not in pair, "split or duplicate bend")
        pair[inside] = i, r, outer
    _require(len(pairs) == 8 and all(len(pair) == 2 for pair in pairs.values()),
             "expected eight paired quarter bends")
    first = next(iter(pairs.values()))
    R, r = first[False][1], first[True][1]
    _require(0 < r < R and min(b-a for a, b in zip(low, high)) > 2*R,
             "invalid radii or no straight leg")
    for pair in pairs.values():
        _require(_close(pair[False][1], R) and _close(pair[True][1], r)
                 and all(_close(row[2], R) for row in pair.values()), "inconsistent bend pair")
    return pairs, R, r


def _skin(faces, owners, bounds, pairs, R, offset):
    """Walk straight tangencies. Each bend must join the expected two flats."""
    skin = {}
    for fold, pair in pairs.items():
        i = pair[offset > 0][0]
        skin[i] = "bend", fold
        side = bounds[fold.sign > 0][fold.axis] - fold.sign * offset
        end = bounds[fold.rear][2] + (-offset if fold.rear else offset)
        neighbors = set()
        for edge in _items(faces[i], TopAbs_EDGE, "Edge"):
            if BRepAdaptor_Curve(edge).GetType() != GeomAbs_Line:
                continue
            lo, hi = _bounds(edge)
            if hi[1-fold.axis] - lo[1-fold.axis] < _EPS:
                continue
            other, = owners(edge) - {i}
            _require(BRepAdaptor_Surface(faces[other]).GetType() == GeomAbs_Plane, "nonplanar leg")
            a, b = _bounds(faces[other])
            if _close(a[fold.axis], side) and _close(b[fold.axis], side):
                tag = "wall", Fold(fold.axis, fold.sign, False)
                _require(_close(a[2], bounds[0][2]+R) and _close(b[2], bounds[1][2]-R),
                         "incomplete wall")
            else:
                _require(_close(a[2], end) and _close(b[2], end), "wrong flange height")
                tag = ("return", fold) if fold.rear else ("base", None)
            _require(skin.setdefault(other, tag) == tag, "shared flange")
            neighbors.add(tag[0])
        _require(neighbors == {"wall", "return" if fold.rear else "base"}, "missing tangency")
    _require(len(skin) == 17, "expected single base, four walls and four returns")
    return skin


def _map(point, tag, bounds, R, ba):
    kind, fold = tag
    xy = list(point[:2])
    if kind == "base":
        return xy
    a, s = fold.axis, fold.sign
    c = bounds[s > 0][a] - s*R
    u = (point[a] - c)*s
    z = point[2] - bounds[0][2] - R
    leg = bounds[1][2] - bounds[0][2] - 2*R
    if kind == "return":
        length = 2*ba + leg - u
    elif kind == "wall":
        length = ba + z
    else:
        angle = math.atan2(z-leg, u) if fold.rear else math.atan2(u, -z)
        _require(-_EPS <= angle <= _QUARTER+_EPS, "unexpected bend quadrant")
        length = (ba+leg if fold.rear else 0) + ba*angle/_QUARTER
    xy[a] = c + s*length
    return xy


def _segments(edge, tag, bounds, R, ba):
    curve = BRepAdaptor_Curve(edge)
    a, b = curve.FirstParameter(), curve.LastParameter()
    bent = tag[0] == "bend"
    if bent:
        count = 128
    elif curve.GetType() == GeomAbs_Line:
        count = 1
    else:
        _require(curve.GetType() == GeomAbs_Circle, "unsupported flat edge")
        count = max(8, math.ceil((b-a)*64))
    points = [_map(curve.Value(a+(b-a)*j/count).Coord(), tag, bounds, R, ba)
              for j in range(count+1)]
    if bent:
        length = sum(math.dist(x, y) for x, y in zip(points, points[1:]))
    else:
        props = GProp_GProps()
        BRepGProp.LinearProperties_s(edge, props)
        length = props.Mass()
    return points, length


def _loops(parts):
    loops = []
    while parts:
        pts, length, zones = parts.pop()
        while math.dist(pts[0], pts[-1]) > _EPS:
            matches = [(i, j) for i, (part, _, _) in enumerate(parts) for j in (0, -1)
                       if math.dist(part[j], pts[-1]) < _EPS]
            _require(len(matches) == 1, "branched or open development")
            i, j = matches[0]
            part, extra, tags = parts.pop(i)
            pts.extend(part[1:] if j == 0 else part[-2::-1])
            zones.update(tags)
            length += extra
        pts[-1] = pts[0]
        area = abs(sum(a*d-b*c for (a, b), (c, d) in zip(pts, pts[1:])))/2
        _require(area > 0, "degenerate development")
        box = [list(map(fn, zip(*pts))) for fn in (min, max)]
        loops.append(dict(area_estimate_mm2=area, bounds_mm=box, length_mm=length,
                          zones=sorted(zones), points_mm=pts))
    return sorted(loops, key=lambda loop: -loop["area_estimate_mm2"])


def _corner_trial(edges, bounds, R, ba, metrics, reference):
    """Try intersecting extended wall edges only at four simple tapered junctions."""
    if len(edges) != 8:
        return None
    corners = []
    da = dl = 0.
    for sx in (-1, 1):
        for sy in (-1, 1):
            signs = sx, sy
            root = [bounds[s > 0][a] - s*R for a, s in enumerate(signs)]
            shifts = []
            ends = []
            for a, s in enumerate(signs):
                hits = [(points, length) for fold, points, length in edges
                        if fold.axis == a and fold.sign == s
                        and min(math.dist(p, root) for p in (points[0], points[-1])) < _EPS]
                if len(hits) != 1:
                    return None
                points, length = hits[0]
                tip = max((points[0], points[-1]), key=lambda p: math.dist(p, root))
                lateral = (tip[1-a] - root[1-a])*signs[1-a]
                if not (_EPS < lateral < ba and _close((tip[a]-root[a])*s, ba)
                        and _close(length, math.hypot(ba, lateral))):
                    return None
                shifts.append(lateral)
                ends.append(tip)
            dy, dx = shifts
            alt = [root[0]+sx*dx, root[1]+sy*dy]
            da += ba*(dx+dy)/2 - dx*dy
            dl += 2*ba-dx-dy-math.hypot(ba, dx)-math.hypot(ba, dy)
            corners.append(dict(junction_mm=root, intersection_mm=alt, wall_ends_mm=ends))
    changed = dict(metrics, net_area_mm2=metrics["net_area_mm2"]+da,
                   outer_cut_mm=metrics["outer_cut_mm"]+dl)
    return dict(method="intersect_wall_edges", corners=corners, metrics=changed,
                area_change_mm2=da, perimeter_change_mm=dl, geometry_verified=False,
                production_release=False, **compare_cutlist(changed, reference))


def _check_skins(loops, inside, area, check):
    _require(len(loops) == len(inside), "different opening counts")
    _require(abs(area-check) < .01, "skin area mismatch")
    for row in loops:
        matches = [other for other in inside if row["zones"] == other["zones"]
                   and abs(row["length_mm"]-other["length_mm"]) < .001
                   and all(math.dist(a, b) < .002 for a, b in zip(row["bounds_mm"], other["bounds_mm"]))]
        _require(len(matches) == 1, "skin outline mismatch")
        inside.remove(matches[0])


def _trace(faces, owners, skin, bounds, R, neutral):
    parts = []
    front_edges = []
    area = 0.
    lines = []
    for i, tag in skin.items():
        kind, fold = tag
        factor = 1
        if kind == "bend":
            radius = BRepAdaptor_Surface(faces[i]).Cylinder().Radius()
            factor = neutral / radius
            lo, hi = _bounds(faces[i])
            a, s = fold.axis, fold.sign
            ba = _QUARTER*neutral
            start = bounds[s > 0][a] - s*R
            if fold.rear:
                start += s*(ba+bounds[1][2]-bounds[0][2]-2*R)
            lines.append(dict(side=fold.name, stage="return" if fold.rear else "base",
                              center_mm=start+s*ba/2, span_mm=[lo[1-a], hi[1-a]]))
        area += _area(faces[i])*factor
        for edge in _items(faces[i], TopAbs_EDGE, "Edge"):
            if len(owners(edge).intersection(skin)) == 1:
                points, length = _segments(edge, tag, bounds, R, _QUARTER*neutral)
                if kind == "bend" and not fold.rear:
                    front_edges.append((fold, points.copy(), length))
                parts.append((points, length, {kind + (fold.name if fold else "")}))
                _require(len(parts) <= 512, "too many contour edges")
    loops = _loops(parts)
    _require(loops and all(len(row["zones"]) == 1 and not row["zones"][0].startswith("bend")
                           for row in loops[1:]), "unsupported opening across bend")
    return area, lines, loops, front_edges


def develop(data, request):
    solid = _read(data)
    bounds = _bounds(solid)
    faces = list(_items(solid, TopAbs_FACE, "Face"))
    _require(len(faces) <= 600, "too many faces")
    edges = [(edge, i) for i, face in enumerate(faces) for edge in _items(face, TopAbs_EDGE, "Edge")]
    _require(len(edges) <= 4096, "too many edges")

    def owners(edge):
        return {i for other, i in edges if edge.IsSame(other)}

    pairs, R, r = _bends(faces, bounds)
    t = R - r
    neutral = r + t*request.k_factor
    outer = _skin(faces, owners, bounds, pairs, R, 0)
    inner = _skin(faces, owners, bounds, pairs, R, t)
    _require(not outer.keys() & inner.keys(), "shared skin")
    for i, face in enumerate(faces):
        if i in outer or i in inner:
            continue
        neighbors = set().union(*(owners(edge) for edge in _items(face, TopAbs_EDGE, "Edge")))
        _require(neighbors.intersection(outer) and neighbors.intersection(inner),
                 "cut wall does not connect both skins")
    area, lines, loops, front_edges = _trace(faces, owners, outer, bounds, R, neutral)
    check, _, inside, _ = _trace(faces, owners, inner, bounds, R, neutral)
    _check_skins(loops, inside, area, check)
    stock = [b-a for a, b in zip(*loops[0]["bounds_mm"])]
    metrics = dict(stock_mm=stock, thickness_mm=t, inner_radius_mm=r, k_factor=request.k_factor,
                   net_area_mm2=area, outer_cut_mm=loops[0]["length_mm"],
                   inner_cut_mm=sum(row["length_mm"] for row in loops[1:]),
                   bends=len(lines), openings=len(loops)-1)
    comparison = compare_cutlist(metrics, request.reference)
    trial = _corner_trial(front_edges, bounds, R, _QUARTER*neutral, metrics, request.reference)
    return dict(source_sha256=request.source.sha256, basis=request.basis, formed_bounds_mm=bounds,
                corner_trial=trial,
                metrics=metrics, skin_area_delta_mm2=area-check, volume_over_thickness_mm2=_volume(solid)/t,
                bend_allowance_mm=_QUARTER*neutral, bends=lines, preview=loops, **comparison,
                forming_verified=False, production_release=False, status="review_only")

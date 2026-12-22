"""Measure local Z-axis openings. Outer rounds and stock height do not define bores."""
from collections import defaultdict
import math

from ..traverse_trial import _walls
from .locator_walls import _items, _profile
from .pad_support import _area
from .slot_revision import _slots
from .step_pair import _bounds, _common, _read, _require_solid, _volume

_EPS = 1e-5


def _ends(solid):
    """Identify planar rims, flat floors, annular shoulders and complete drill cones."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    mouths, floors, shoulders, tips = [], [], [], []
    cones = defaultdict(float)
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        reverse = face.Orientation() == TopAbs_REVERSED
        if surface.GetType() == GeomAbs_Cone:
            cone = surface.Cone()
            if abs(cone.Axis().Direction().Z()) < 1-1e-12 or cone.Direct() != reverse:
                continue
            x, y, z = cone.Apex().Coord()
            lo, hi = (pt[2] for pt in _bounds(face))
            cones[tuple(round(v, 7) for v in (x, y, z, lo, hi, abs(cone.SemiAngle())))] += _area(face)
            continue
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        n = plane.Axis().Direction().Z()
        if abs(n) < 1-1e-12:
            continue
        sign = 1 if (n > 0) == (plane.Direct() != reverse) else -1
        outer = BRepTools.OuterWire_s(face)
        inside = []
        for wire in _items(face, TopAbs_WIRE, "Wire"):
            if not wire.IsSame(outer):
                profile = _profile(wire)
                inside.append(profile)
                if profile and profile["kind"] == "round":
                    mouths.append((*profile["center_mm"], profile["width_mm"], sign))
        edge = _profile(outer)
        if not edge or edge["kind"] != "round":
            continue
        rim = (*edge["center_mm"], edge["width_mm"], sign)
        if not inside:
            floors.append(rim)
        elif (len(inside) == 1 and inside[0] and inside[0]["kind"] == "round"
              and math.dist(edge["center_mm"], inside[0]["center_mm"]) <= _EPS):
            shoulders.append((*rim, inside[0]["width_mm"]))
    for (x, y, apex, low, high, angle), area in cones.items():
        sign = 1 if abs(apex-low) <= _EPS else -1
        base = high if sign == 1 else low
        height = abs(base-apex)
        radius = height*math.tan(angle)
        if (min(abs(apex-low), abs(apex-high)) <= _EPS and height > _EPS
                and math.isclose(area, math.pi*radius*math.hypot(height, radius), rel_tol=1e-6, abs_tol=1e-6)):
            tips.append((x, y, base, 2*radius, sign, height, round(2*math.degrees(angle), 4)))
    return mouths, floors, shoulders, tips


def _bore(center, chain, ends):
    """One or two adjoining full cylindrical spans with two proven terminations."""
    mouths, floors, shoulders, tips = ends
    used = set()

    def rim(rows, z, d, sign):
        point = (*center, z, d, sign)
        for i, row in enumerate(rows):
            if math.dist(point, row[:5]) <= _EPS:
                if rows is mouths:
                    used.add(i)
                return row
        return None

    if len(chain) > 2:
        return None
    d, low, high = chain[0]
    counter, entry = None, None
    if len(chain) == 2:
        upper, step, high = chain[1]
        entry = 1 if upper > d else -1
        large, d = max(upper, d), min(upper, d)
        shoulder = rim(shoulders, step, large, entry)
        if (not shoulder or abs(shoulder[-1]-d) > _EPS or not rim(mouths, step, d, entry)):
            return None
        counter = (large, high-step if entry == 1 else step-low)
    bottom = rim(mouths, low, chain[0][0], -1)
    top = rim(mouths, high, chain[-1][0], 1)
    through = bool(bottom and top)
    tip_depth, angle = 0., None
    if not through:
        if not (bottom or top):
            return None
        sign = 1 if top else -1
        if entry is not None and sign != entry:
            return None
        entry = sign
        end = low if top else high
        tip = rim(tips, end, d, sign)
        if tip:
            tip_depth, angle = tip[-2:]
        elif not rim(floors, end, d, sign):
            return None
    entry = entry or 1
    span = (low-tip_depth, high) if entry == 1 else (low, high+tip_depth)
    return dict(center_mm=center, diameter_mm=d, span_mm=span, depth_mm=high-low, through=through,
                kind="counterbore" if counter else "simple", face="top" if entry == 1 else "bottom",
                counterbore_mm=counter, drill_point_angle_deg=angle, drill_point_depth_mm=tip_depth), used


def _slot_rows(solid):
    rows = []
    for row, tool in _slots(solid):
        a, b = row["openings"]
        x, y, z = a["center_mm"]
        u, v, w = b["center_mm"]
        if math.hypot(x-u, y-v) > _EPS or abs(w-z) <= _EPS:
            continue
        if _common(solid, tool) > 1e-7:
            raise ValueError("obstructed STEP slot")
        start, end = a["end_centers_mm"]
        angle = math.degrees(math.atan2(end[1]-start[1], end[0]-start[0]))
        rows.append(dict(center_mm=(x, y), width_mm=row["width_mm"], center_distance_mm=math.dist(start, end),
                         length_mm=row["length_mm"], angle_deg=round(angle, 7) % 180,
                         span_mm=(min(w, z), max(w, z)), through=True))
    return sorted(rows, key=lambda r: r["center_mm"])


def plate_bore_map(source) -> dict:
    """Accept STEP bytes or one OCP solid. Simple through holes use top as a convention.

    Depth includes the counterbore and excludes the point. Span includes the point.
    Passing only accounts for supported opening profiles, not the whole part.
    """
    solid = _read(source) if isinstance(source, bytes) else _require_solid(source)
    ends = _ends(solid)
    walls = defaultdict(list)
    for x, y, d, low, high in _walls(solid, 2):
        walls[x, y].append((d, low, high))
    if len(ends[0]) > 512 or len(walls) > 256:
        raise ValueError("too many axial bores")
    used, bores, unresolved = set(), [], []
    for center, spans in sorted(walls.items()):
        chains = []
        for span in sorted(spans, key=lambda s: s[1]):
            if not chains or abs(chains[-1][-1][2]-span[1]) > _EPS:
                chains.append([])
            chains[-1].append(span)
        for chain in chains:
            result = _bore(center, chain, ends)
            if not result:
                unresolved.append(dict(center_mm=center, reason="unsupported_bore_ends"))
                continue
            row, indices = result
            used.update(indices)
            bores.append(row)
    for i, (x, y, z, d, _) in enumerate(ends[0]):
        if i not in used:
            unresolved.append(dict(center_mm=(x, y), z_mm=z, diameter_mm=d, reason="unmatched_round_opening"))
    try:
        slots = _slot_rows(solid)
    except ValueError as exc:
        slots = []
        unresolved.append(dict(reason="unverified_slot", detail=str(exc)))
    return dict(scope="axial_plate_openings", bounds_mm=_bounds(solid), volume_mm3=_volume(solid),
                bores=bores, slots=slots, unresolved=unresolved, passed=not unresolved,
                thread_verified=False, production_release=False)

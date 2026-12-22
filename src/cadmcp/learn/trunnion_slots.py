"""Measure opposing trunnion cheeks and registered pilot mouths in the common +X frame."""
import math

from .arc_slot import _body
from .arc_washer import _sweep
from .locator_walls import _items, _profile
from .recessed_slots import _check_wall
from .step_pair import _bounds, _common, _require_solid

_EPS = 1e-5


def _angle(point, axis):
    return round(math.degrees(math.atan2(point[1]-axis[1], point[0]-axis[0])), 7) % 360.


def _faces(part):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    for f in _items(part, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(f)
        if surf.GetType() != GeomAbs_Plane:
            continue
        p = surf.Plane()
        n = p.Axis().Direction().Z()
        if abs(n) < 1-1e-12:
            continue
        sign = 1 if (n > 0) == (p.Direct() != (f.Orientation() == TopAbs_REVERSED)) else -1
        outer = BRepTools.OuterWire_s(f)
        for wire in _items(f, TopAbs_WIRE, "Wire"):
            if not wire.IsSame(outer):
                yield sign, p.Location().Z(), wire


def _slot(wire, axis, radius):
    """Match two end caps and a continuous outer arc. Allow an inner edge relief."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE

    curves = []
    for edge in _items(wire, TopAbs_EDGE, "Edge"):
        c = BRepAdaptor_Curve(edge)
        if c.GetType() != GeomAbs_Circle:
            continue
        point = c.Circle().Location().Coord()[:2]
        curves.append((point, math.dist(point, axis), c.Circle().Radius(), c.LastParameter()-c.FirstParameter()))
    outer = [(r, angle) for _, d, r, angle in curves if d < _EPS and r > radius+_EPS]
    caps = [(pt, r, angle) for pt, d, r, angle in curves if abs(d-radius) < _EPS]
    if not outer and not caps:
        return None
    if not outer or not caps:
        raise ValueError("unresolved trunnion slot at pitch circle")
    reach = outer[0][0]-radius
    ends = {}
    for pt, r, angle in caps:
        if abs(r-reach) > _EPS:
            raise ValueError("inconsistent arc end radius")
        theta = _angle(pt, axis)
        ends[theta] = ends.get(theta, 0.)+angle
    if len(ends) != 2 or any(abs(v-math.pi)*reach > _EPS for v in ends.values()):
        raise ValueError("incomplete slot end caps")
    sweep = math.degrees(sum(a for _, a in outer))
    relief = set()
    for pt, d, r, _ in curves:
        if (d < _EPS and abs(abs(r-radius)-reach) < _EPS) or abs(d-radius) < _EPS:
            continue
        if abs(d-(radius-reach)) > _EPS or r >= reach:
            raise ValueError("unsupported trunnion relief")
        relief.add((_angle(pt, axis), round(r, 7)))
    a, b = sorted(ends)
    if abs((b-a)-sweep) > 1e-5:
        a, b = b, a+360
    if abs((b-a)-sweep) > 1e-5:
        raise ValueError("slot opening angle mismatch")
    return dict(interval_deg=[a, b], width_mm=2*reach, relief_deg_radius_mm=[list(v) for v in sorted(relief)])


def _cheek(part, axis, radius):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.gp import gp_Vec

    shell, = _items(part, TopAbs_SHELL, "Shell")
    mouths = list(_faces(part))
    limits = [min(z for sign, z, _ in mouths if sign < 0), max(z for sign, z, _ in mouths if sign > 0)]
    if math.dist(limits, [p[2] for p in _bounds(part)]) > _EPS:
        raise ValueError("unexpected trunnion cheek faces")
    rows = []
    back = []
    for sign, z, wire in mouths:
        row = _slot(wire, axis, radius)
        if row is None:
            continue
        if abs(z-limits[int(sign > 0)]) > _EPS:
            raise ValueError("unexpected recessed arc slot")
        if sign < 0:
            back.append(row)
            continue
        # Verify the real wall as well as the full nominal swept disk. A local
        # widening of the inner rim must never hide an obstruction in the arc.
        _check_wall(part, shell, (dict(center_mm=[*axis, z]), wire), limits[0])
        a, b = map(math.radians, row["interval_deg"])
        nominal = _sweep(axis, radius, a, b, z, row["width_mm"]/2)
        swept = BRepPrimAPI_MakePrism(nominal, gp_Vec(0, 0, limits[0]-z)).Shape()
        if _common(part, swept) > 0:
            raise ValueError("obstructed nominal trunnion travel")
        rows.append(row)
    if not rows or len(back) != len(rows) or any(
            sum(math.dist(s["interval_deg"], t["interval_deg"]) <= _EPS
                and abs(s["width_mm"]-t["width_mm"]) <= _EPS for t in back) != 1 for s in rows):
        raise ValueError("missing or ambiguous through slots")
    return sorted(rows, key=lambda row: row["interval_deg"]), limits


def _holes(part, axis, radius):
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_SHELL

    shell, = _items(part, TopAbs_SHELL, "Shell")
    walls = {}
    for f in _items(part, TopAbs_FACE, "Face"):
        s = BRepAdaptor_Surface(f)
        if s.GetType() != GeomAbs_Cylinder:
            continue
        c = s.Cylinder()
        if c.Direct() == (f.Orientation() == TopAbs_REVERSED) and abs(c.Axis().Direction().Z()) > 1-1e-12:
            for e in _items(f, TopAbs_EDGE, "Edge"):
                walls.setdefault(hash(e), []).append((f, e))
    entries = {-1: {}, 1: {}}
    for sign, z, wire in _faces(part):
        profile = _profile(wire)
        if not profile or profile["kind"] != "round":
            continue
        center = profile["center_mm"][:2]
        if abs(math.dist(center, axis)-radius) > _EPS:
            continue
        angle = _angle(center, axis)
        if angle not in entries[sign] or sign*z > sign*entries[sign][angle][0]:
            entries[sign][angle] = (z, wire, profile)
    rows = []
    for sign, mouths in entries.items():
        for angle, (z, wire, profile) in sorted(mouths.items()):
            # A cross-drill may interrupt a pilot. Credit only the first
            # uninterrupted band from the registered opening, not a drill tip.
            depths = []
            for edge in _items(wire, TopAbs_EDGE, "Edge"):
                face, = [f for f, e in walls.get(hash(edge), ()) if edge.IsSame(e)]
                for e in _items(face, TopAbs_EDGE, "Edge"):
                    if BRepAdaptor_Curve(e).GetType() == GeomAbs_Line:
                        continue
                    d = [sign*(z-p[2]) for p in _bounds(e)]
                    if max(d) > _EPS:
                        depths.append(min(d))
            depth = min(depths)-.001
            if depth <= _EPS:
                raise ValueError("interrupted pilot at its opening")
            _check_wall(part, shell, (profile, wire), z-sign*depth)
            rows.append(dict(side=sign, angle_deg=angle, mouth_x_mm=z, center_yz_mm=profile["center_mm"][:2],
                             pilot_mm=profile["width_mm"], straight_lower_mm=depth))
    return rows, sorted(entries[-1]), sorted(entries[1])


def measure_trunnion_slots(left, right, block, axis_yz, pitch_radius_mm):
    """X-axis measurements. Angles in degrees start at +Y and increase toward +Z."""
    if len(axis_yz) != 2 or not all(map(math.isfinite, (*axis_yz, pitch_radius_mm))) or pitch_radius_mm <= 0:
        raise ValueError("invalid trunnion axis or pitch radius")
    parts = [_body(_require_solid(p), "X")[0] for p in (left, right, block)]
    (slots, a), (other, b) = [_cheek(p, axis_yz, pitch_radius_mm) for p in parts[:2]]
    width, depth = slots[0]["width_mm"], a[1]-a[0]
    if (abs(depth-(b[1]-b[0])) > _EPS or len(slots) != len(other)
            or any(abs(s["width_mm"]-width) > _EPS for s in slots+other)
            or any(math.dist(s["interval_deg"], t["interval_deg"]) > _EPS
                   or s["relief_deg_radius_mm"] != t["relief_deg_radius_mm"] for s, t in zip(slots, other))):
        raise ValueError("mismatched left and right arc slots")
    holes, angles, opposite = _holes(parts[2], axis_yz, pitch_radius_mm)
    if not holes or len(angles) != len(opposite) or math.dist(angles, opposite) > _EPS:
        raise ValueError("mismatched left and right pilot arrays")
    pilot = holes[0]["pilot_mm"]
    x = [holes[0]["mouth_x_mm"], holes[-1]["mouth_x_mm"]]
    if (not a[1]-_EPS <= x[0] < x[1] <= b[0]+_EPS
            or any(abs(h["mouth_x_mm"]-x[int(h["side"] > 0)]) > _EPS
                   or abs(h["pilot_mm"]-pilot) > _EPS for h in holes)):
        raise ValueError("inconsistent pilot diameter or face registration")
    return dict(axis_yz=list(axis_yz), pitch_radius_mm=pitch_radius_mm, slot_width_mm=width,
                slots_deg=[s["interval_deg"] for s in slots], slots=slots, depth_mm=depth, spans_mm=[a, b],
                holes_deg=angles, holes=holes, pilot_mm=pilot, mouths_x_mm=x, thread_verified=False)

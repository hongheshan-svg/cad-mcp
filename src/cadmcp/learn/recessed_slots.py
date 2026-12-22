"""Measure paired through and head-clearance capsules on a flat STEP plate."""
import math

from .locator_walls import _items, _profile
from .pad_support import _area, _boolean
from .step_pair import _bounds, _common, _require_solid

_EPS = 1e-6


def _axis(profile):
    a, b = profile["end_centers_mm"]
    pitch = math.dist(a, b)
    if min(abs(a[0]-b[0]), abs(a[1]-b[1])) > _EPS or abs(a[2]-b[2]) > _EPS:
        raise ValueError("expected an X or Y slot axis")
    return 0 if abs(a[1]-b[1]) <= _EPS else 90, pitch


def _same_axis(a, b):
    angle, pitch = _axis(a)
    other, length = _axis(b)
    return (angle == other and abs(pitch-length) <= _EPS
            and math.dist(a["center_mm"][:2], b["center_mm"][:2]) <= _EPS)


def _take(mouths, profile):
    hits = [i for i, (p, _) in enumerate(mouths)
            if _same_axis(p, profile) and abs(p["width_mm"]-profile["width_mm"]) <= _EPS]
    if len(hits) != 1:
        raise ValueError("missing or ambiguous slot mouth")
    return mouths.pop(hits[0])


def _check_wall(solid, shell, opening, z):
    """The entire swept perimeter must coincide with the shell, including split faces."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec

    profile, wire = opening
    vector = gp_Vec(0., 0., z-profile["center_mm"][2])
    walls = BRepPrimAPI_MakePrism(wire, vector).Shape()
    covered = _area(_boolean(BRepAlgoAPI_Common(shell, walls)))
    if not math.isclose(covered, _area(walls), abs_tol=1e-6, rel_tol=1e-8):
        raise ValueError("incomplete recessed slot wall")
    tool = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(wire).Face(), vector).Shape()
    if _common(solid, tool) > 1e-7:
        raise ValueError("obstructed recessed slot")


def _rectangle(wire, bounds):
    """Four stock sides may be joined by clipped or rounded corners."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    def sides(point):
        return {(i, j) for i in (0, 1) for j in (0, 1) if abs(point[i]-bounds[j][i]) <= _EPS}

    straight, corners = set(), {}
    for edge in _items(wire, TopAbs_EDGE, "Edge"):
        curve = BRepAdaptor_Curve(edge)
        start, end = curve.FirstParameter(), curve.LastParameter()
        a, b = sorted(curve.Value(k).Coord()[:2] for k in (start, end))
        sa, sb = sides(a), sides(b)
        if sa & sb and curve.GetType() == GeomAbs_Line:
            straight.update(sa & sb)
        elif (len(sa) == len(sb) == 1 and len({axis for axis, _ in sa | sb}) == 2
              and (curve.GetType() == GeomAbs_Line or
                   (curve.GetType() == GeomAbs_Circle and abs(end-start-math.pi/2) <= _EPS))):
            # Use the adjacent stock sides, not the order of nearly equal X coordinates.
            key = frozenset(sa | sb)
            if key in corners:
                raise ValueError("ambiguous rectangular corner")
            corners[key] = (*a, *b, *curve.Value((start+end)/2).Coord()[:2])
        else:
            raise ValueError("expected a rectangular plate outline")
    if len(straight) != 4:
        raise ValueError("expected four rectangular plate sides")
    return corners


def _horizontal_faces(solid, bounds, limits):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    mouths, shoulders, outlines = {}, [], []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Plane:
            continue
        plane = surf.Plane()
        n = plane.Axis().Direction().Z()
        if abs(n) < 1-1e-12:
            continue
        sign = 1 if (n > 0) == (plane.Direct() != (face.Orientation() == TopAbs_REVERSED)) else -1
        z = plane.Location().Z()
        outer = BRepTools.OuterWire_s(face)
        inner = [(_profile(w), w) for w in _items(face, TopAbs_WIRE, "Wire") if not w.IsSame(outer)]
        if any(p is None for p, _ in inner):
            raise ValueError("unrecognized plate opening")
        if abs(z-limits[sign]) <= _EPS:
            if sign in mouths:
                raise ValueError("expected one full plate face on each side")
            mouths[sign] = [(p, w) for p, w in inner if p["kind"] == "slot"]
            outlines.append(_rectangle(outer, bounds))
            continue
        head = _profile(outer)
        if head and head["kind"] == "round" and all(p["kind"] == "round" for p, _ in inner):
            continue
        if (not head or head["kind"] != "slot" or len(inner) != 1 or inner[0][0]["kind"] != "slot"
                or not limits[-1]+_EPS < z < limits[1]-_EPS):
            raise ValueError("expected a complete annular slot shoulder")
        narrow = inner[0][0]
        wide, small = head["width_mm"], narrow["width_mm"]
        if wide-small <= _EPS or not _same_axis(head, narrow):
            raise ValueError("recessed slot layers differ in center, pitch or axis")
        _, pitch = _axis(head)
        area = (wide-small)*(pitch+math.pi*(wide+small)/4)
        if not math.isclose(_area(face), area, abs_tol=1e-6, rel_tol=1e-8):
            raise ValueError("incomplete slot shoulder")
        shoulders.append((sign, z, narrow, head))
    if len(mouths) != 2 or not 1 <= len(shoulders) <= 64:
        raise ValueError("expected 1 to 64 recessed through slots in a full-thickness plate")
    a, b = outlines
    if a.keys() != b.keys() or any(math.dist(a[key], b[key]) > _EPS for key in a):
        raise ValueError("plate outlines differ through the thickness")
    return mouths, shoulders


def recessed_slots(solid) -> list[dict]:
    """Return measured dimensions in the solid frame. Reject incomplete or mixed layers."""
    from OCP.TopAbs import TopAbs_SHELL

    low, high = _bounds(_require_solid(solid))
    limits = {-1: low[2], 1: high[2]}
    shell, = _items(solid, TopAbs_SHELL, "Shell")
    mouths, shoulders = _horizontal_faces(solid, (low, high), limits)
    head_side, level = shoulders[0][:2]

    def mm(v):
        return round(v, 8) or 0.

    rows = []
    for side, z, slot, head in shoulders:
        if side != head_side or abs(z-level) > _EPS:
            raise ValueError("inconsistent recessed slot side or depth")
        _check_wall(solid, shell, _take(mouths[side], head), z)
        _check_wall(solid, shell, _take(mouths[-side], slot), z)
        angle, pitch = _axis(head)
        rows.append(dict(center_mm=list(map(mm, head["center_mm"][:2])), angle_deg=angle, pitch_mm=mm(pitch),
                         slot_width_mm=mm(slot["width_mm"]), head_width_mm=mm(head["width_mm"]),
                         slot_z_mm=sorted(map(mm, (limits[-side], z))), head_z_mm=sorted(map(mm, (limits[side], z)))))
    if any(mouths.values()):
        raise ValueError("unpaired through slot or missing shoulder")
    return sorted(rows, key=lambda r: r["center_mm"])

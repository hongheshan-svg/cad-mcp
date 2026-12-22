"""Verify a single cylindrical pilot bore, optionally chamfered at either end."""
import math

from ..traverse_trial import _walls
from .locator_walls import _items
from .pad_support import _area
from .plate_bore_map import _ends
from .step_pair import _bounds, _common, _require_solid

_EPS = 1e-5


def _band(body, center, z, radii):
    """Require two complete circular seams and unbroken inner wall between them.

    Half faces and reversed axes occur in neutral files. An area match alone can
    miss a small cross-drilling, so inspect every trimming edge as well.
    """
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED

    conical = radii[0] != radii[1]
    turns, area = [0., 0.], 0.
    for face in _items(body, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != (GeomAbs_Cone if conical else GeomAbs_Cylinder):
            continue
        wall = surf.Cone() if conical else surf.Cylinder()
        if (wall.Direct() != (face.Orientation() == TopAbs_REVERSED)
                or math.hypot(*wall.Axis().Direction().Coord()[:2]) > 1e-8
                or math.dist(wall.Location().Coord()[:2], center) > _EPS
                or math.dist([p[2] for p in _bounds(face)], z) > _EPS):
            continue
        if conical:
            predicted = [abs(h-wall.Apex().Z())*math.tan(abs(wall.SemiAngle())) for h in z]
            if math.dist(predicted, radii) > _EPS:
                continue
        elif abs(wall.Radius()-radii[0]) > _EPS:
            continue
        area += _area(face)
        for edge in _items(face, TopAbs_EDGE, "Edge"):
            curve = BRepAdaptor_Curve(edge)
            a, b = curve.FirstParameter(), curve.LastParameter()
            if curve.GetType() == GeomAbs_Line:
                if math.dist(sorted((curve.Value(a).Z(), curve.Value(b).Z())), z) <= _EPS:
                    continue
            elif curve.GetType() == GeomAbs_Circle:
                circle = curve.Circle()
                i = int(abs(circle.Location().Z()-z[1]) < abs(circle.Location().Z()-z[0]))
                if (math.dist(circle.Location().Coord(), (*center, z[i])) <= _EPS
                        and abs(circle.Radius()-radii[i]) <= _EPS
                        and math.hypot(*circle.Axis().Direction().Coord()[:2]) <= 1e-8):
                    turns[i] += b-a
                    continue
            raise ValueError("interrupted pivot wall")
    expected = math.pi*sum(radii)*math.hypot(z[1]-z[0], radii[1]-radii[0])
    if (any(abs(turn-math.tau) > 1e-7 for turn in turns)
            or not math.isclose(area, expected, rel_tol=1e-6, abs_tol=1e-6)):
        raise ValueError("incomplete cylindrical or chamfer wall")


def inspect_pivot_bore(body, pivot_mm, span_mm):
    """Measure a through bore in the supplied Z span. Only straight wall counts for location."""
    from .step_access import _cylinder

    if (any(not isinstance(v, (list, tuple)) or len(v) != 2 for v in (pivot_mm, span_mm))
            or not all(type(v) in (int, float) and math.isfinite(v) for v in (*pivot_mm, *span_mm))
            or span_mm[1]-span_mm[0] <= _EPS):
        raise ValueError("expected a finite pivot and increasing Z span")
    _require_solid(body)
    walls = [(x, y, d, lo, hi) for x, y, d, lo, hi in _walls(body, 2)
             if math.dist((x, y), pivot_mm) <= _EPS and lo < span_mm[1] and hi > span_mm[0]]
    if len(walls) != 1:
        raise ValueError("expected one complete cylindrical pivot wall")
    x, y, d, lo, hi = walls[0]
    center, cylinder = [x, y], [lo, hi]
    _band(body, center, cylinder, [d/2, d/2])
    mouths = _ends(body)[0]
    diameters, losses, chamfers = [], [], []
    for i, (side, sign) in enumerate((("bottom", -1), ("top", 1))):
        openings = [r for r in mouths if r[4] == sign and math.dist(r[:3], (x, y, span_mm[i])) <= _EPS]
        if len(openings) != 1:
            raise ValueError("missing or ambiguous pivot rim: "+side)
        _, _, end, diameter, _ = openings[0]
        axial, radial = sign*(end-cylinder[i]), (diameter-d)/2
        if abs(axial) <= _EPS and abs(radial) <= _EPS:
            axial = 0.
        elif axial > _EPS and radial > _EPS:
            z = sorted([end, cylinder[i]])
            _band(body, center, z, [diameter/2, d/2] if not i else [d/2, diameter/2])
            chamfers.append(dict(side=side, span_mm=z, axial_mm=axial, radial_mm=radial,
                                 angle_deg=math.degrees(math.atan2(radial, axial))))
        else:
            raise ValueError("unexpected pivot termination: "+side)
        diameters.append(diameter)
        losses.append(axial)
    if _common(body, _cylinder((x, y, 0.), (0., 0., 1.), d/2, *span_mm)):
        raise ValueError("obstructed pivot passage")
    return dict(passed=True, through=True, center_mm=center, diameter_mm=d, span_mm=list(span_mm),
                cylinder_span_mm=cylinder, usable_length_mm=hi-lo, chamfers=chamfers,
                bottom_chamfer_mm=losses[0], top_chamfer_mm=losses[1],
                bottom_diameter_mm=diameters[0], top_diameter_mm=diameters[1])

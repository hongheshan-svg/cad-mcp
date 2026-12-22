"""Measure a solid, chamfered locating tip and the first shoulder above it."""
import math

from ..traverse_trial import _walls
from .channel_export import _solid
from .locator_walls import _items, _profile
from .pad_support import _area
from .pivot_bore import _band
from .plate_bore_map import _ends
from .port_body import _turned
from .slot_bridge import _box
from .step_change import _difference
from .step_pair import _bounds, _overlap, _require_solid

_EPS = 1e-5


def _rim(wire, center, z):
    """A concentric circular rim or one with evenly spaced equal wrench flats."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    radii, flats = [], []
    for edge in _items(wire, TopAbs_EDGE, "Edge"):
        c = BRepAdaptor_Curve(edge)
        if c.GetType() == GeomAbs_Circle:
            circle = c.Circle()
            if math.dist(circle.Location().Coord(), (*center, z)) > _EPS:
                raise ValueError("off-axis shoulder rim")
            radii.append(circle.Radius())
        elif c.GetType() == GeomAbs_Line:
            a, b = (c.Value(t).Coord()[:2] for t in (c.FirstParameter(), c.LastParameter()))
            radii.extend((math.dist(center, a), math.dist(center, b)))
            x, y = [(u+v)/2-o for u, v, o in zip(a, b, center, strict=True)]
            flats.append((math.atan2(y, x), math.hypot(x, y)))
        else:
            raise ValueError("unsupported shoulder contour")
    if not radii or max(radii)-min(radii) > _EPS:
        raise ValueError("inconsistent shoulder rim")
    outer = min(radii)
    if not flats:
        return outer, outer, 0
    angles, offsets = zip(*sorted(flats))
    n = len(flats)
    if (n < 2 or n % 2 or max(offsets)-min(offsets) > _EPS
            or any(abs(a-angles[0]-math.tau*i/n)*outer > _EPS for i, a in enumerate(angles))):
        raise ValueError("asymmetric shoulder flats")
    return min(offsets), outer, n


def _shoulder(solid, center, z, radius):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        sign = -1 if plane.Direct() == (face.Orientation() == TopAbs_REVERSED) else 1
        if sign*plane.Axis().Direction().Z() > -1+1e-12 or abs(plane.Location().Z()-z) > _EPS:
            continue
        outer = BRepTools.OuterWire_s(face)
        inner = [w for w in _items(face, TopAbs_WIRE, "Wire") if not w.IsSame(outer)]
        hole = _profile(inner[0]) if len(inner) == 1 else None
        if (not hole or hole["kind"] != "round" or math.dist(hole["center_mm"], (*center, z)) > _EPS
                or abs(hole["width_mm"]-2*radius) > _EPS):
            continue
        small, large, n = _rim(outer, center, z)
        if not radius+_EPS < small <= large:
            raise ValueError("no continuous shoulder around tip")
        segment = large**2*math.acos(small/large)-small*math.sqrt(large**2-small**2)
        area = _area(face)
        if not math.isclose(area, math.pi*(large**2-radius**2)-n*segment, rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError("incomplete shoulder area")
        return dict(shoulder_diameter_mm=2*small, shoulder_outer_diameter_mm=2*large,
                    shoulder_flats=n, shoulder_area_mm2=area)
    raise ValueError("missing coaxial downward shoulder")


def measure_tip(solid) -> dict:
    """Measure in world +Z. Shoulder diameter is inscribed, not its corner envelope."""
    from OCP.TopAbs import TopAbs_SHELL

    _require_solid(solid)
    if len(list(_items(solid, TopAbs_SHELL, "Shell"))) != 1:
        raise ValueError("expected a solid pin without internal shells")
    lo, hi = _bounds(solid)
    tips = [r for r in _ends(solid)[1] if abs(r[2]-lo[2]) <= _EPS and r[4] == -1]
    walls = _walls(solid, 2, inner=False)
    if len(tips) != 1 or not walls:
        raise ValueError("expected one circular end and a complete outer cylinder")
    x, y, z, end_d, _ = tips[0]
    _, _, diameter, start, shoulder = min(walls, key=lambda w: w[3])
    center = [x, y]
    if (any(math.dist(center, wall[:2]) > _EPS for wall in walls) or start-z <= _EPS or diameter-end_d <= _EPS
            or shoulder >= hi[2]-_EPS):
        raise ValueError("expected a coaxial end chamfer, straight tip and upper shoulder")
    # Reversing the solid makes its external surfaces the inner bands checked
    # by the bore reader, including trimmed edges on split cylindrical faces.
    _band(solid.Reversed(), center, [z, start], [end_d/2, diameter/2])
    _band(solid.Reversed(), center, [start, shoulder], [diameter/2]*2)
    rim = _shoulder(solid, center, shoulder, diameter/2)
    # Independent volume comparison below the shoulder also excludes material
    # projecting elsewhere and blind bores approaching from the opposite end.
    crop = _box(lo[0]-1, hi[0]+1, lo[1]-1, hi[1]+1, z-1, shoulder)
    volume, cut = _overlap(solid, crop)
    expected = _solid(_turned((x, y, 0.), (0., 0., 1.),
                              [(z, end_d/2), (start, diameter/2), (shoulder, diameter/2)]))
    if not _difference(expected, _solid(cut))["same_solid"]:
        raise ValueError("tip material differs from the solid turned profile")
    return dict(center_mm=center, diameter_mm=diameter, end_z_mm=z, end_diameter_mm=end_d,
                straight_start_z_mm=start, shoulder_z_mm=shoulder, projection_mm=shoulder-z,
                straight_length_mm=shoulder-start, chamfer_axial_mm=start-z,
                chamfer_radial_mm=(diameter-end_d)/2, volume_mm3=volume, **rim)

"""Symmetric straight lead-ins and two square retaining grooves on a +Z pin."""
from hashlib import sha256
import math

from ..jaw_pickup import _face_area
from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .locator_walls import _items
from .step_change import _difference
from .step_pair import _bounds, _read, _require_solid, _volume_center, _write_step


_EPS = 2e-6


def make_lead_pin(*, length_mm, diameter_mm, shoulder_span_mm, groove_mm,
                  root_diameter_mm, lead_mm, tip_diameter_mm):
    """Revolve a closed meridian. Groove widths extend outwards from the inner shoulders."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt

    values = [length_mm, diameter_mm, shoulder_span_mm, groove_mm,
              root_diameter_mm, lead_mm, tip_diameter_mm]
    _numbers(values, 7)
    inner = (length_mm-shoulder_span_mm)/2
    outer = inner-groove_mm
    if (min(values) <= _EPS or outer-lead_mm <= _EPS
            or diameter_mm-max(root_diameter_mm, tip_diameter_mm) <= _EPS):
        raise ValueError("expected two distinct grooves, straight outer lands and tapered ends")

    half = [(0., 0.), (0., tip_diameter_mm), (lead_mm, diameter_mm),
            (outer, diameter_mm), (outer, root_diameter_mm),
            (inner, root_diameter_mm), (inner, diameter_mm)]
    polygon = BRepBuilderAPI_MakePolygon()
    for z, d in half + [(length_mm-z, d) for z, d in reversed(half)]:
        polygon.Add(gp_Pnt(d/2, 0., z))
    polygon.Close()
    profile = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    axis = gp_Ax1(gp_Pnt(0., 0., 0.), gp_Dir(0., 0., 1.))
    return _require_solid(BRepPrimAPI_MakeRevol(profile, axis).Shape())


def _cones(solid):
    """Recover the two axial end circles of each complete conical face."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cone
    from OCP.TopAbs import TopAbs_FACE

    rows = []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cone:
            continue
        axis = surface.Cone().Axis()
        if (math.hypot(*axis.Location().Coord()[:2]) > _EPS
                or math.hypot(*axis.Direction().Coord()[:2]) > 1e-9):
            raise ValueError("off-axis pin lead")
        points = [surface.Value(0., v).Coord()
                  for v in (surface.FirstVParameter(), surface.LastVParameter())]
        (lo, r0), (hi, r1) = sorted((z, math.hypot(x, y)) for x, y, z in points)
        area = math.pi*(r0+r1)*math.hypot(hi-lo, r1-r0)
        if not math.isclose(_face_area(face), area, abs_tol=1e-6, rel_tol=1e-8):
            raise ValueError("incomplete pin lead surface")
        rows.append((lo, hi, 2*r0, 2*r1))
    return sorted(rows)


def export_lead_pin(*, length_mm, diameter_mm, shoulder_span_mm, groove_mm,
                    root_diameter_mm, lead_mm, tip_diameter_mm) -> tuple[bytes, dict]:
    """Check the reopened STEP against the requested dimensions and original material."""
    original = make_lead_pin(length_mm=length_mm, diameter_mm=diameter_mm,
                             shoulder_span_mm=shoulder_span_mm, groove_mm=groove_mm,
                             root_diameter_mm=root_diameter_mm, lead_mm=lead_mm,
                             tip_diameter_mm=tip_diameter_mm)
    raw = _write_step(original)
    saved = _read(raw)
    d, root, tip = diameter_mm, root_diameter_mm, tip_diameter_mm
    a, b = (length_mm-shoulder_span_mm)/2, (length_mm+shoulder_span_mm)/2
    stations = (lead_mm, a-groove_mm, a, b, b+groove_mm, length_mm-lead_mm)
    walls = sorted(_walls(saved, 2, inner=False), key=lambda row: row[3])
    expected = [(0., 0., dia, lo, hi) for dia, lo, hi in
                zip((d, root, d, root, d), stations[:-1], stations[1:], strict=True)]
    if len(walls) != 5 or any(math.dist(w, e) > _EPS for w, e in zip(walls, expected)):
        raise ValueError("changed pin lands or groove registration")
    cones = _cones(saved)
    leads = [(0., lead_mm, tip, d), (length_mm-lead_mm, length_mm, d, tip)]
    if len(cones) != 2 or any(math.dist(c, e) > _EPS for c, e in zip(cones, leads)):
        raise ValueError("changed pin lead or end diameter")

    # Stock less the two annular cuts and the material outside the two frusta.
    target = math.pi/4 * (length_mm*d*d - 2*groove_mm*(d*d-root*root)
                          - 2*lead_mm*(d-tip)*(2*d+tip)/3)
    volume, center = _volume_center(saved)
    if (not math.isclose(volume, target, abs_tol=1e-6, rel_tol=1e-9)
            or math.dist(center, (0., 0., length_mm/2)) > _EPS):
        raise ValueError("changed lead pin volume or centroid")
    difference = _difference(original, saved)
    if not difference["same_solid"]:
        raise ValueError("lead pin geometry changed on STEP readback")
    return raw, dict(passed=True, readback=True, same_solid=True, solid_count=1,
                     sha256=sha256(raw).hexdigest(), bounds_mm=_bounds(saved),
                     volume_mm3=volume, expected_volume_mm3=target, centroid_mm=center,
                     bands=[dict(z_mm=[lo, hi], diameter_mm=dia) for _, _, dia, lo, hi in walls],
                     leads=[dict(z_mm=[lo, hi], diameters_mm=[d0, d1]) for lo, hi, d0, d1 in cones],
                     difference=difference, native_verified=False, production_release=False)

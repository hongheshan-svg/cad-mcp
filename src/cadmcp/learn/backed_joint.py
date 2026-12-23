"""Read registered +Z counterbore, through pilot and solid backing stacks."""
import math

from .locator_walls import _items
from .plate_bore_map import _bore

_EPS = 1e-6


def _planes(shape, z, sign):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    for face in _items(shape, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        outward = 1 if plane.Direct() != (face.Orientation() == TopAbs_REVERSED) else -1
        if (math.dist(plane.Axis().Direction().Coord(), (0, 0, sign*outward)) <= 1e-9
                and abs(plane.Location().Z()-z) <= _EPS):
            yield face


def _gauge(axis, diameter, low, high):
    from .step_access import _cylinder

    return _cylinder((*axis, 0.), (0., 0., 1.), diameter/2, low, high)


def _passage(axis, walls, ends, count, name):
    hits = sorted(((d, low, high) for x, y, d, low, high in walls if math.dist((x, y), axis) <= _EPS),
                  key=lambda wall: wall[1])
    if (len(hits) != count or any(abs(a[2]-b[1]) > _EPS for a, b in zip(hits, hits[1:]))):
        raise ValueError(f"missing or interrupted {name} cylindrical walls at {axis}")
    result = _bore(axis, hits, ends)
    if not result or not result[0]["through"]:
        raise ValueError(f"unverified {name} opening or shoulder at {axis}")
    return result[0]


def _same(actual, expected):
    return math.isclose(actual, expected, rel_tol=1e-8, abs_tol=1e-6)

"""Read registered +Z counterbore, through pilot and solid backing stacks."""
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .locator_walls import _items
from .pad_support import _area, _boolean
from .plate_bore_map import _bore, _ends
from .port_body import _residual
from .step_pair import _bounds, _common, _require_solid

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


def _contact(lower, upper, z):
    """Actual coplanar patches. A distant contact cannot qualify a particular axis."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    first, second = list(_planes(lower, z, 1)), list(_planes(upper, z, -1))
    if not 1 <= len(first)*len(second) <= 256:
        raise ValueError("missing or ambiguous stack contact planes")
    patches = []
    for a in first:
        for b in second:
            patch = _boolean(BRepAlgoAPI_Common(a, b))
            if _area(patch) > _EPS:
                patches.append(patch)
    if not patches:
        raise ValueError("no common stack contact patch")
    return patches


def _gauge(axis, diameter, low, high):
    from .step_access import _cylinder

    return _cylinder((*axis, 0.), (0., 0., 1.), diameter/2, low, high)


def _area_at(patches, axis, diameter, z):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    tool = _gauge(axis, diameter, z-1, z+1)
    return math.fsum(_area(_boolean(BRepAlgoAPI_Common(face, tool))) for face in patches)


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


def measure_stack(clamped, tapped, backing, axes, pilot_mm, nominal_mm) -> list[dict]:
    """Use measured planar limits and full-radius material tests, never a centre ray.

    The pilot remains an unthreaded cylinder. Requiring material up to the nominal
    thread diameter is a geometry check only, without evidence of actual threads.
    """
    from .step_change import _cut_shape

    _numbers([pilot_mm, nominal_mm], 2)
    if (not 0 < pilot_mm < nominal_mm or not isinstance(axes, (list, tuple)) or not 1 <= len(axes) <= 64):
        raise ValueError("expected a pilot smaller than the nominal diameter and 1 to 64 axes")
    sites = [tuple(_numbers(axis, 2)) for axis in axes]
    if any(math.dist(a, b) <= nominal_mm for i, a in enumerate(sites) for b in sites[:i]):
        raise ValueError("duplicate or overlapping nominal thread axes")

    bounds = [_bounds(_require_solid(part)) for part in (clamped, tapped, backing)]
    (low, mating), (start, rear), (support, high) = [(a[2], b[2]) for a, b in bounds]
    if (not low < mating < rear < high or abs(start-mating) > _EPS or abs(support-rear) > _EPS):
        raise ValueError("expected three contacting layers in increasing Z order")
    first, second = _contact(clamped, tapped, mating), _contact(tapped, backing, rear)
    bores = _walls(clamped, 2), _ends(clamped)
    pilots = _walls(tapped, 2), _ends(tapped)
    rows = []
    for axis in sites:
        hole = _passage(axis, *bores, 2, "clamped")
        thread = _passage(axis, *pilots, 1, "pilot")
        if hole["face"] != "bottom" or hole["kind"] != "counterbore":
            raise ValueError(f"expected a counterbore opening toward negative Z at {axis}")
        head, recess = hole["counterbore_mm"]
        clearance = hole["diameter_mm"]
        if (not head > clearance > nominal_mm or abs(thread["diameter_mm"]-pilot_mm) > _EPS
                or math.dist(hole["span_mm"], (low, mating)) > 2*_EPS
                or math.dist(thread["span_mm"], (start, rear)) > 2*_EPS):
            raise ValueError(f"inconsistent counterbore, clearance or through pilot at {axis}")
        seat = hole["span_mm"][0]+recess
        ring = math.pi*(nominal_mm**2-pilot_mm**2)/4
        stock = _gauge(axis, nominal_mm, support, high)
        if (_residual(stock, backing) or
                not _same(_common(stock, backing), math.pi*nominal_mm**2/4*(high-support))):
            raise ValueError(f"backing not solid over nominal diameter and thickness at {axis}")
        # A complete pilot cylinder alone does not prove the land around it.
        annulus = _cut_shape(_gauge(axis, nominal_mm, start, rear), _gauge(axis, pilot_mm, start-1, rear+1))
        if _residual(annulus, tapped) or not _same(_common(annulus, tapped), ring*(rear-start)):
            raise ValueError(f"interrupted nominal pilot land at {axis}")
        contact = _area_at(first, axis, head, mating)
        supported = _area_at(second, axis, nominal_mm, rear)
        if contact <= _EPS or not _same(supported, ring):
            raise ValueError(f"missing local stack contact at {axis}")
        rows.append(dict(axis_mm=axis, seat_z_mm=seat, grip_mm=mating-seat, recess_mm=recess,
                         head_bore_mm=head, clearance_bore_mm=clearance, tapped_thickness_mm=rear-start,
                         backing_thickness_mm=high-support, seat_area_mm2=math.pi*(head**2-clearance**2)/4,
                         contact_area_mm2=contact, backing_contact_mm2=supported, thread_verified=False))
    return rows

"""Measure external stop-pin sites and machine a new nominal receiving plate."""
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _contact, _EPS, _gauge, _passage, _same
from .backed_pattern import _replay
from .locator_walls import _items
from .plate_bore_map import _ends
from .port_body import _residual
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _common, _require_solid
from .translation import _gap


def _straight_runs(body, bounds, side, bottom, top):
    """Project any interruption within the working height onto the side's offset axis."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.gp import gp_Pnt

    i = "XY".index(side[1])
    j = 1-i
    sign = 1 if side[0] == "+" else -1
    plane_at = bounds[int(sign > 0)][i]
    low, high = bounds[0][j], bounds[1][j]
    wire = BRepBuilderAPI_MakePolygon()
    for u, z in ((low, bottom), (high, bottom), (high, top), (low, top)):
        wire.Add(gp_Pnt(plane_at, u, z) if i == 0 else gp_Pnt(u, plane_at, z))
    wire.Close()
    missing = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    for face in _items(body, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        normal = plane.Axis().Direction().Coord()[i]
        if (face.Orientation() == TopAbs_REVERSED) == plane.Direct():
            normal = -normal
        if normal*sign >= 1-1e-12 and abs(plane.Location().Coord()[i]-plane_at) <= _EPS:
            missing = _cut_shape(missing, face)
            if not any(_items(missing, TopAbs_FACE, "Face")):
                break
    runs = [(low, high)]
    for face in _items(missing, TopAbs_FACE, "Face"):
        a, b = (p[j] for p in _bounds(face))
        runs = [(x, y) for u, v in runs for x, y in ((u, min(a, v)), (max(u, b), v)) if y-x > _EPS]
    return i, sign, plane_at, runs


def _stock(body, axis, diameter, low, high, name):
    cylinder = _gauge(axis, diameter, low, high)
    expected = math.pi*(diameter/2)**2*(high-low)
    if _residual(cylinder, body) or not _same(_common(cylinder, body), expected):
        raise ValueError(f"incomplete {name} at pin {axis}")


def pin_layout(clamped, tapped, sites, diameter_mm, projection_mm, insertion_mm, web_min_mm,
               side_margin_mm, *, backing=None):
    """Return the new tapped body, straight nominal pins in site order, and geometric evidence.

    +Z is insertion. The exposed length is on the negative-Z side of the mating plane.
    Offsets are absolute assembly coordinates. End margin excludes the pin radius.
    """
    _numbers([diameter_mm, projection_mm, insertion_mm, web_min_mm, side_margin_mm], 5)
    if (min(diameter_mm, projection_mm, insertion_mm, web_min_mm) <= 0 or side_margin_mm < 0
            or not isinstance(sites, (list, tuple)) or not 1 <= len(sites) <= 64):
        raise ValueError("expected positive pin dimensions, web and 1 to 64 sites")
    bounds = _bounds(_require_solid(clamped))
    front, mating = (v[2] for v in bounds)
    start, rear = (v[2] for v in _bounds(_require_solid(tapped)))
    pin_start, pin_end = mating-projection_mm, mating+insertion_mm
    if abs(start-mating) > _EPS or pin_start < front-_EPS or pin_end >= rear-_EPS:
        raise ValueError("invalid mating plane, projection height or pin end gap")
    _contact(clamped, tapped, mating)
    if backing is not None:
        stop, back = (v[2] for v in _bounds(_require_solid(backing)))
        if abs(stop-rear) > _EPS:
            raise ValueError("backing does not meet the tapped plate")
        _contact(tapped, backing, rear)

    radius = diameter_mm/2
    # Start with the leading end at the first plane of the upper member.
    # One cylinder is the exact swept union of this straight axial translation.
    sweep_start = front-(projection_mm+insertion_mm)
    sides, rows = {}, []
    for site in sites:
        if not isinstance(site, dict) or site.get("side") not in ("+X", "-X", "+Y", "-Y"):
            raise ValueError("expected a signed X or Y side")
        side = site["side"]
        offset, gap = _numbers([site.get("offset_mm"), site.get("gap_mm")], 2)
        if gap < 0:
            raise ValueError("negative pin gap")
        if side not in sides:
            sides[side] = _straight_runs(clamped, bounds, side, pin_start, mating)
        i, sign, location, runs = sides[side]
        margins = [min(offset-a, b-offset)-radius for a, b in runs if a <= offset <= b]
        if len(margins) != 1 or margins[0] < side_margin_mm-_EPS:
            raise ValueError(f"interrupted straight side or insufficient end margin at {side} {offset:g}")
        outer = location+sign*(radius+gap)
        axis = (outer, offset) if i == 0 else (offset, outer)
        if any(math.dist(axis, row["axis_mm"])-diameter_mm < web_min_mm-_EPS for row in rows):
            raise ValueError("insufficient web between pin holes")
        _stock(tapped, axis, diameter_mm+2*web_min_mm, start, rear, "full-depth pin web")
        if backing is not None:
            _stock(backing, axis, diameter_mm, stop, back, "solid backing")
        rows.append(dict(side=side, axis_mm=axis, offset_mm=offset, gap_mm=gap, side_margin_mm=margins[0],
                         pin_z_mm=(pin_start, pin_end), end_gap_mm=rear-pin_end,
                         sweep_z_mm=(sweep_start, pin_end), insertion_travel_mm=pin_end-front,
                         contact_length_mm=projection_mm if gap == 0 else 0.))

    cuts = [(r["axis_mm"], diameter_mm, start, rear) for r in rows]
    revised = _replay(tapped, cuts, restore=False)
    delta = _difference(tapped, revised)
    if (delta["added"]["count"] or not _same(delta["removed"]["volume_mm3"],
                                             math.pi*radius**2*(rear-start)*len(rows))):
        raise ValueError("unexpected material change during drilling")
    if not _difference(tapped, _replay(revised, cuts, restore=True))["same_solid"]:
        raise ValueError("inverse pin replay did not recover the tapped plate")
    walls, ends = _walls(revised, 2), _ends(revised)
    pins = []
    for row in rows:
        axis = row["axis_mm"]
        bore = _passage(axis, walls, ends, 1, "pin")
        if abs(bore["diameter_mm"]-diameter_mm) > _EPS or math.dist(bore["span_mm"], (start, rear)) > 2*_EPS:
            raise ValueError("changed through pin bore")
        pin = _gauge(axis, diameter_mm, pin_start, pin_end)
        sweep = _gauge(axis, diameter_mm, sweep_start, pin_end)
        if (_common(sweep, clamped) or _common(sweep, revised)
                or abs(_gap(sweep, clamped)-row["gap_mm"]) > _EPS):
            raise ValueError(f"obstructed nominal pin path at {axis}")
        if backing is not None and (_common(sweep, backing) or abs(_gap(sweep, backing)-row["end_gap_mm"]) > _EPS):
            raise ValueError(f"insufficient backing clearance at {axis}")
        pins.append(pin)
    return revised, pins, dict(passed=True, sites=rows, mating_z_mm=mating, tapped_thickness_mm=rear-start,
                               end_gap_mm=rear-pin_end, removed_mm3=delta["removed"]["volume_mm3"],
                               inverse_same_solid=True, backing_verified=backing is not None,
                               insertion_path_checked=True, verified_web_min_mm=web_min_mm,
                               fit_verified=False, production_release=False, new_manufacture_only=True)

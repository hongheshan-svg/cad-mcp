"""Conservative projected bearing rings on a registered counterbored joint."""
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _contact, _EPS, _gauge, _passage, _planes, _same
from .locator_walls import _items
from .pad_support import _area, _boolean
from .plate_bore_map import _ends
from .port_body import _residual
from .step_change import _cut_shape
from .step_pair import _bounds, _common, _require_solid


def _support_area(ring, patches, expected, label, axis):
    """Intersect the actual planar footprint, then reject any residual face."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_FACE

    remaining = ring
    covered = 0.
    for patch in patches:
        area = _area(_boolean(BRepAlgoAPI_Common(remaining, patch)))
        if area > 0:
            covered += area
            remaining = _cut_shape(remaining, patch)
            if not any(_items(remaining, TopAbs_FACE, "Face")):
                break
    if not _same(covered, expected) or any(_items(remaining, TopAbs_FACE, "Face")):
        raise ValueError(f"incomplete {label} bearing ring at {axis}")
    return covered


def measure_support(clamped, tapped, sites, bearing_outer_min_mm, bearing_inner_max_mm,
                    axis_offset_mm=0., *, bore_growth_mm=0.) -> list[dict]:
    """Bound the annulus shared by every allowed head position about each bore axis.

    Diameters describe flat bearing limits, excluding the head chamfer and root
    transition. The offset is a radial bound, with no preferred XY direction.
    Additional clearance bore growth is also radial, measured from the bore axis.
    """
    _numbers([bearing_outer_min_mm, bearing_inner_max_mm, axis_offset_mm, bore_growth_mm], 4)
    if not 0 < bearing_inner_max_mm < bearing_outer_min_mm or min(axis_offset_mm, bore_growth_mm) < 0:
        raise ValueError("expected ordered positive bearing diameters and a nonnegative radial offset")
    if not isinstance(sites, (list, tuple)) or not 1 <= len(sites) <= 64:
        raise ValueError("expected 1 to 64 measured stack sites")
    if not all(isinstance(row, dict) for row in sites):
        raise ValueError("invalid stack site")
    axes = [tuple(_numbers(row.get("axis_mm"), 2)) for row in sites]
    if any(math.dist(a, b) <= _EPS for i, a in enumerate(axes) for b in axes[:i]):
        raise ValueError("duplicate support axis")

    low, mating = (point[2] for point in _bounds(_require_solid(clamped)))
    start, rear = (point[2] for point in _bounds(_require_solid(tapped)))
    if abs(mating-start) > _EPS:
        raise ValueError("support interface no longer registered")
    patches = _contact(clamped, tapped, mating)
    bores = _walls(clamped, 2), _ends(clamped)
    pilots = _walls(tapped, 2), _ends(tapped)
    result = []
    for axis, site in zip(axes, sites, strict=True):
        # Never credit a saved total seat area, or silently reuse it after a revision.
        head = _passage(axis, *bores, 2, "clamped")
        pilot = _passage(axis, *pilots, 1, "pilot")
        if head["face"] != "bottom" or head["kind"] != "counterbore":
            raise ValueError(f"expected negative Z counterbore at {axis}")
        diameter, recess = head["counterbore_mm"]
        bore = head["diameter_mm"]
        seat = head["span_mm"][0]+recess
        values = dict(head_bore_mm=diameter, clearance_bore_mm=bore, seat_z_mm=seat, recess_mm=recess,
                      grip_mm=mating-seat, tapped_thickness_mm=rear-start)
        actual = _numbers([site.get(k) for k in values], len(values))
        if (any(abs(a-b) > _EPS for a, b in zip(actual, values.values(), strict=True))
                or math.dist(head["span_mm"], (low, mating)) > 2*_EPS
                or math.dist(pilot["span_mm"], (start, rear)) > 2*_EPS or pilot["diameter_mm"] >= bore):
            raise ValueError(f"stale or incompatible support measurements at {axis}")

        # Erode the outer radius and dilate the central exclusion by the offset.
        outer = min(diameter, bearing_outer_min_mm-2*axis_offset_mm)
        inner = max(bore+2*bore_growth_mm, bearing_inner_max_mm+2*axis_offset_mm)
        if outer-inner <= 2*_EPS:
            raise ValueError(f"no continuous bearing ring at {axis}")
        expected = math.pi*(outer**2-inner**2)/4
        column = _cut_shape(_gauge(axis, outer, seat, mating), _gauge(axis, inner, seat-1, mating+1))
        bottom, = _planes(column, seat, -1)
        top, = _planes(column, mating, 1)
        seat_area = _support_area(bottom, _planes(clamped, seat, -1), expected, "seat", axis)
        interface = _support_area(top, patches, expected, "interface", axis)
        if _residual(column, clamped) or not _same(_common(column, clamped), expected*(mating-seat)):
            raise ValueError(f"interrupted bearing column at {axis}")
        result.append(dict(axis_mm=axis, outer_mm=outer, inner_mm=inner, width_mm=(outer-inner)/2,
                           area_mm2=min(expected, seat_area, interface), seat_area_mm2=seat_area,
                           interface_area_mm2=interface))
    return result

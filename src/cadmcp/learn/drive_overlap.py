"""Bound nominal X-axis drive interference without certifying screw threads."""
import math

from .overlap_regions import describe_overlap
from .port_body import _cut
from .step_change import _difference
from .step_pair import _bounds, _overlap, _require_solid, _volume, _volume_center


def inspect_drive_overlap(rod, receiver, *, axis_mm, outer_mm, pilot_mm, span_mm) -> dict:
    """Compare the complete common solid with a finite annulus, in world mm.

    The registered span is an allowed envelope. A chamfer or split nut can
    leave some of it empty. No overlap is not evidence of engagement.
    """
    from .step_access import _cylinder

    if (any(not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in (axis_mm, span_mm))
            or any(type(n) not in (float, int) or not math.isfinite(n) or math.ulp(n) > 1e-6
                   for n in (*axis_mm, outer_mm, pilot_mm, *span_mm))
            or not 0 < pilot_mm < outer_mm or span_mm[0] >= span_mm[1]):
        raise ValueError("expected finite YZ center, ordered pilot and major diameters and increasing X span")
    try:
        for body in (rod, receiver):
            _volume_center(_require_solid(body))
        volume, common = _overlap(rod, receiver)
        proof = describe_overlap(rod, receiver, volume, common)
        if not proof["matched"]:
            raise ValueError(f"inconsistent drive intersections: {proof['reason']}")
        result = dict(within_zone=False, volume_mm3=volume, reverse_volume_mm3=proof["reverse_volume_mm3"],
                      regions=proof["regions"], bounds_mm=_bounds(common) if volume else None,
                      axis_mm=list(axis_mm), span_mm=list(span_mm), pilot_mm=pilot_mm, outer_mm=outer_mm,
                      thread_verified=False, motion_authorized=False, production_release=False)
        if not volume:
            return dict(result, outside_mm3=0., reason="no_overlap")

        x0, x1 = span_mm
        axis, direction = (0., *axis_mm), (1., 0., 0.)
        zone = _cut(_cylinder(axis, direction, outer_mm/2, x0, x1),
                    _cylinder(axis, direction, pilot_mm/2, x0-1., x1+1.))
        capacity = math.pi*(outer_mm-pilot_mm)*(outer_mm+pilot_mm)*(x1-x0)/4
        if not math.isclose(_volume(zone), capacity, rel_tol=1e-9, abs_tol=1e-7):
            raise ValueError("invalid drive annulus")
        # Common minus zone is the violation. Never subtract the unoccupied
        # part of the zone from it, even for equal-volume misplaced rings.
        delta = _difference(zone, common)
        outside = delta["added"]
        if not math.isclose(volume, delta["common_mm3"]+outside["volume_mm3"], rel_tol=1e-8, abs_tol=1e-6):
            raise ValueError("inconsistent drive overlap partition")
        result.update(within_zone=outside["count"] == 0, outside_mm3=outside["volume_mm3"],
                      outside_regions=outside["regions"], outside_truncated=outside["truncated"],
                      unoccupied_mm3=delta["removed"]["volume_mm3"], zone_volume_mm3=capacity,
                      reason="outside_zone" if outside["count"] else None)
        return result
    except (ArithmeticError, TypeError, AttributeError, RuntimeError) as exc:
        raise ValueError("could not verify the nominal drive intersection") from exc

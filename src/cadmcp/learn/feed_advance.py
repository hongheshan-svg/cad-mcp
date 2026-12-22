"""Straight +Z sliding with a stationary +X-up plate and a second, material-strip proof."""
from itertools import pairwise

from ..ir.assembly_resolve import translate
from ..stepped_joint import _numbers
from ..support_envelope import _hull, _point
from .channel_export import _solid
from .contact_sweep import contact_sweep
from .feed_bearing import _GUARD, _PLANE, _boundary, _faces, _margin, inspect_bearing
from .locator_walls import _items
from .pad_support import _area, _boolean
from .slot_bridge import _box
from .step_change import _cut_shape
from .step_pair import _bounds, _mounted


def _rectangle(x, y0, y1, z0, z1):
    _, face = next(_faces(_box(x-1., x, y0, y1, z0, z1), 1))
    return face


def _strips(surface, x, travel):
    """Accept whole Y strips only. Face bounds and endpoint contact alone never suffice."""
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE

    lo, hi = _bounds(surface)
    z0, z1 = lo[2], hi[2]
    if z1-z0 <= travel+_GUARD:
        return
    # Every inner wire contributes split points as well as the outer perimeter.
    # Reject the entire Y band of a hole even if one end would remain usable.
    breaks = sorted({p[1] for edge in _items(surface, TopAbs_EDGE, "Edge") for p in _bounds(edge)})
    for y0, y1 in pairwise(breaks):
        if y1-y0 <= _GUARD:
            continue
        strip = _rectangle(x, y0, y1, z0, z1)
        missing = _cut_shape(strip, surface)
        if any(True for _ in _items(missing, TopAbs_FACE, "Face")):
            continue
        # [z0, z1-travel] + [0, travel] is contained in the proven strip.
        yield _rectangle(x, y0, y1, z0, z1-travel), _bounds(strip)


def _common_support(product, plate, x, travel, center, errors):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_FACE

    result = dict(supported=False, status="unresolved", reason=None, area_mm2=0., margin_mm=None,
                  center_yz_mm=center, error_yz_mm=errors, patches=[], hull_yz_mm=[],
                  scope="continuous_strips_in_initial_product_frame", numerical_guard_mm=_GUARD)
    bottoms = [face for level, face in _faces(product, -1) if abs(level-x) <= _PLANE]
    vertices, chord_error = set(), 0.
    for level, top in _faces(plate, 1):
        if abs(level-x) > _PLANE:
            continue
        for region, strip in _strips(top, level, travel):
            for bottom in bottoms:
                clipped = _boolean(BRepAlgoAPI_Common(bottom, region))
                for patch in _items(clipped, TopAbs_FACE, "Face"):
                    area = _area(patch)
                    if area <= _GUARD**2:
                        continue
                    boundary = _boundary(patch)
                    if not boundary:
                        return dict(result, reason="unsupported_patch_boundary")
                    points, error = boundary
                    vertices.update(points)
                    chord_error = max(chord_error, error)
                    result["patches"].append(dict(x_mm=x, area_mm2=area, bounds_mm=_bounds(patch),
                                                  proven_strip_mm=strip))
                    result["area_mm2"] += area
    hull = _hull({p: _point(p) for p in vertices})
    if len(hull) < 3:
        return dict(result, reason="no_continuous_support_strip")
    margin, edge, corner = _margin(hull, center, errors)
    result.update(hull_yz_mm=hull, margin_mm=margin, limiting_edge_yz_mm=edge,
                  limiting_center_yz_mm=corner, chord_error_mm=chord_error)
    # A poor lower bound is inconclusive. Other contacts might carry the part.
    if margin <= _GUARD:
        return dict(result, reason="insufficient_common_hull")
    return dict(result, supported=True, status="supported")


def inspect_slide(product, plate, travel_mm, center_mm, error_yz_mm) -> dict:
    """Prove nominal nonpenetration and a gravity-support lower bound throughout travel."""
    travel, = _numbers([travel_mm], 1)
    if travel <= 0:
        raise ValueError("expected positive +Z sliding travel")
    center = list(_numbers(center_mm, 3))
    errors = list(_numbers(error_yz_mm, 2))
    product, plate = _solid(product), _solid(plate)
    start = inspect_bearing(product, plate, center, errors)
    finish = _mounted(product, translate(0., 0., travel)[:3], copy=False)
    end = inspect_bearing(finish, plate, [*center[:2], center[2]+travel], errors)
    # Relative motion of the plate avoids replacing a complex product by its
    # bounding box. Include all faces, including those off the bearing plane.
    sweep = contact_sweep(plate, product, (0., 0., -travel), curve_budget=256)
    result = dict(status="unresolved", supported=False, reason=None, travel_mm=travel,
                  start=start, end=end, sweep=sweep, common_support=None, area_mm2=None, margin_mm=None,
                  motion_authorized=False, production_release=False, scope="nominal_slide_static_gravity_only")
    if sweep["status"] == "overlap":
        return dict(result, status="blocked", reason="penetration")
    for key, bearing in (("start", start), ("end", end)):
        if not bearing["supported"]:
            return dict(result, status=bearing["status"], reason=key+"_"+bearing["reason"])
    if sweep["status"] != "no_nominal_overlap":
        return dict(result, reason="sweep_unresolved")
    x = start["patches"][0]["x_mm"]
    if abs(end["patches"][0]["x_mm"]-x) > _PLANE:
        return dict(result, reason="multiple_contact_levels")
    common = _common_support(product, plate, x, travel, center[1:], errors)
    if common["area_mm2"] > min(start["area_mm2"], end["area_mm2"])+_GUARD:
        return dict(result, reason="inconsistent_common_area")
    return dict(result, status=common["status"], supported=common["supported"], reason=common["reason"],
                area_mm2=common["area_mm2"], margin_mm=common["margin_mm"], common_support=common)

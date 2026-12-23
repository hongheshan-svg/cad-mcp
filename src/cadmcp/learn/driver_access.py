"""Conditional straight insertion checks against all registered carrier solids."""
from ..catalogs.driver import DriverAccess as DriverAccess


def _sweep(mounted, origin, radius):
    from .stack_access import _hit
    from .step_access import _cylinder
    from .step_scene import EPS

    x, y, z = origin
    if not 1e-5 <= radius <= 50000:
        raise ValueError("invalid driver sweep radius")
    probe = None
    obstacles = []
    for key, body in mounted.items():
        low, high = body["low"], body["high"]
        if (high[2] < z-EPS or x+radius < low[0]-EPS or x-radius > high[0]+EPS
                or y+radius < low[1]-EPS or y-radius > high[1]+EPS):
            continue
        if probe is None:
            end = max(b["high"][2] for b in mounted.values()) + 1
            probe = _cylinder(origin, (0, 0, 1), radius, 0, end-z)
        hit = _hit(probe, body["solid"], z, 1)
        if hit["status"] != "separated":
            if body.get("kind") == "obstacle":
                obstacles.append(dict(obstacle=key, **hit))
            else:
                obstacles.append(dict(carrier=key, **hit))
    return dict(start_mm=origin, radius_mm=radius, obstacles=obstacles)


def review_driver(bolt, mounted, fit, driver, translation_bound, gap=0.):
    """Start at the lowest possible head top relative to the model mouth."""
    depth = bolt["seat_depth_mm"]
    if depth <= driver.depth_error_mm:
        raise ValueError("nonpositive minimum seat depth")
    cover = depth-driver.depth_error_mm-driver.head_height_max_mm
    reach = depth+driver.depth_error_mm-driver.head_height_min_mm
    x, y = bolt["center_mm"][:2]
    # Box expansion in axial and radial coordinates conservatively encloses
    # the requested Euclidean clearance, including at the lower tool rim.
    z = bolt["entry_mm"][2]-reach-gap
    # Radial inflation includes the screw offset, mouth contraction and any
    # additional setup motion, relative to the nominal STEP carrier positions.
    inflate = (fit.head_position_error_mm + fit.seat_diameter_loss_mm/2
               + driver.extra_radial_mm + translation_bound + gap)
    bit = _sweep(mounted, [x, y, z], driver.bit_diameter_mm/2+inflate)
    holder = _sweep(mounted, [x, y, z+driver.exposed_above_head_mm], driver.holder_diameter_mm/2+inflate)
    reasons = []
    if cover-driver.cover_required_mm <= 1e-8:
        reasons.append("head_cover_limit")
    for name, sweep in (("bit", bit), ("holder", holder)):
        if sweep["obstacles"]:
            reasons.append(name+"_path_review")
    return dict(required_gap_mm=gap, translation_bound_mm=translation_bound, radial_inflation_mm=inflate,
                cover_min_mm=cover, deepest_head_top_mm=reach,
                holder_above_mouth_min_mm=driver.exposed_above_head_mm-reach,
                bit=bit, holder=holder, reasons=reasons, production_release=False)

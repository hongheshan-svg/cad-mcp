"""Nominal empty bore paths through two registered, contacting extruded plates."""
import math

from .ir.resolve import dist_to_outline

_EPS = 1e-7


def _gap(point, profile):
    """Signed distance to the actual nominal profile, positive inside."""
    if profile.shape == "polygon":
        return dist_to_outline(point, profile.outline)
    data = profile.data
    x, y = (v-c for v, c in zip(point, data["center"], strict=True))
    if profile.shape == "circle":
        return data["diameter"]/2 - math.hypot(x, y)
    if profile.shape == "slot":
        angle = math.radians(data["angle"])
        u, v = math.cos(angle), math.sin(angle)
        half = (data["length"]-data["width"])/2
        return data["width"]/2 - math.hypot(max(0., abs(x*u+y*v)-half), y*u-x*v)
    if profile.shape == "rect":
        r = data["corner_radius"]
        a, b = abs(x)-data["width"]/2+r, abs(y)-data["height"]/2+r
        return r - math.hypot(max(0., a), max(0., b)) - min(0., max(a, b))
    raise ValueError("unsupported locator pocket")


def _mouth(part, inst, radius):
    """Only name a pocket when the complete circle is on its exposed floor."""
    x, y, z = inst.xyz
    floors = []
    for p in part.pockets:
        if p["face"] != "top":
            if p["face"] != "bottom" or _gap((x, y), p["profile"]) >= -radius-_EPS:
                return None
            continue
        start = part.bbox.zmax if p["at"] is None else p["at"]
        floor = start-p["depth"]
        if floor > z+_EPS:
            continue
        gap = _gap((x, y), p["profile"])
        if gap < -radius-_EPS:
            continue
        if (abs(start-part.bbox.zmax) > _EPS or abs(floor-z) > _EPS
                or p["through"] or gap <= radius+_EPS):
            return None
        floors.append(p["name"])
    if not floors and abs(z-part.bbox.zmax) <= _EPS:
        return dict(kind="top_face")
    if len(floors) == 1:
        return dict(kind="pocket_floor", pocket=floors[0])
    return None


def bore_path_checker(base, moving, fixed, loose):
    """Return a local geometric witness, independent of pin or seal installation."""
    if (any(p.base_type != "extrude" or p.bosses for p in (base, moving))
            or fixed.at is not None or fixed.csink or loose.csink
            or not loose.through or not (fixed.through or fixed.drill_point_exit_depth is not None)):
        return None
    exit_depth = fixed.depth if fixed.through else fixed.drill_point_exit_depth
    exit_dia = fixed.drill if fixed.through else 2*fixed.drill_point_exit_radius
    if exit_dia <= _EPS or any(abs(i.xyz[2]-exit_depth-base.bbox.zmin) > _EPS for i in fixed.instances):
        return None
    mouths = [_mouth(moving, i, loose.drill/2) for i in loose.instances]
    clear = [_mouth(base, i, fixed.drill/2) is not None for i in fixed.instances]
    shift = base.bbox.zmax-moving.bbox.zmin

    def check(indices, cosine, sine, tx, ty):
        rows = []
        for inst, mouth, index in zip(loose.instances, mouths, indices, strict=True):
            x, y, z = inst.xyz
            a, b, c = fixed.instances[index].xyz
            entry = [tx+cosine*x-sine*y, ty+sine*x+cosine*y, z+shift]
            mismatch = math.dist(entry[:2], [a, b])
            if (mouth is None or not clear[index] or mismatch > _EPS or abs(z-loose.depth-moving.bbox.zmin) > _EPS
                    or abs(c-base.bbox.zmax) > _EPS):
                rows.append(dict(base_index=index, moving_index=inst.index, status="unresolved"))
                continue
            # A disk centred on the fixed axis fits inside both bores.
            rows.append(dict(base_index=index, moving_index=inst.index, status="open_if_empty",
                             moving_mouth=mouth, entry_mm=entry, interface_mm=[a, b, c],
                             exit_mm=[a, b, c-exit_depth], exit_diameter_mm=exit_dia,
                             exit_kind="through" if fixed.through else "drill_point",
                             centered_diameter_mm=min(exit_dia, loose.drill-2*mismatch),
                             moving_straight_mm=loose.depth, base_straight_mm=fixed.depth))
        return dict(axes=rows, scope="two_plates_in_contact_without_hardware",
                    seal_verified=False, production_release=False)
    return check

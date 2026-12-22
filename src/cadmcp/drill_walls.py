"""Match complete drilled walls and conical ends in part coordinates, in mm."""
import math

from .ir.resolve import SIDE_AXIS


def paired_support_taps(part, h):
    return (part.base_type == "extrude" and part.profile is not None and part.profile.shape == "polygon"
            and len(part.holes) == 1 and len(h.instances) == 2 and not part.pockets and not part.bosses
            and h.type == "tapped" and h.face in SIDE_AXIS and not h.through and bool(h.drill_point_depth)
            and not (h.slot or h.cbore or h.csink or h.drill_point_exit_depth))


def drill_wall_plan(part):
    """Check toleranced side pilots, paired polygon support taps and point breakthroughs."""
    rows = []
    if part.base_type != "extrude":
        return rows
    for h in part.holes:
        side = h.face in SIDE_AXIS and h.type == "tapped" and (
            h.pilot_depth_tolerance is not None or h.thread_depth_tolerance is not None
            or paired_support_taps(part, h))
        if not (side or h.drill_point_exit_depth is not None):
            continue
        if h.through or not h.drill_point_depth or h.slot or h.cbore or h.csink:
            continue
        radius = h.drill / 2
        exit_radius = h.drill_point_exit_radius
        length = h.drill_point_depth if not exit_radius else h.drill_point_exit_depth - h.depth
        for inst in h.instances:
            def center(depth):
                return [x - depth*n for x, n in zip(inst.xyz, inst.normal, strict=True)]

            rows.append(dict(group=h.name, index=inst.index, entry_mm=list(inst.xyz),
                             normal=list(inst.normal), diameter_mm=h.drill, depth_mm=h.depth,
                             bottom_mm=center(h.depth), exit_diameter_mm=2*exit_radius,
                             exit_mm=center(h.drill_point_exit_depth) if exit_radius else None,
                             wall_area_mm2=math.pi*h.drill*h.depth,
                             cone_area_mm2=math.pi*(radius+exit_radius)*math.hypot(length, radius-exit_radius)))
    return rows


def _rim(rim, center, diameter, axis):
    return (math.dist(rim["center_mm"], center) <= 1e-5
            and abs(2*rim["radius_mm"] - diameter) <= 1e-5
            and min(math.dist(rim["axis"], [sign*n for n in axis]) for sign in (-1, 1)) <= 1e-7)


def _matches(row, wall, rims_only):
    axis, diameter = row["normal"], row["diameter_mm"]
    rims = wall["circular_rims"]
    if len(rims) != 2 or abs(2*wall["radius_mm"] - diameter) > 1e-5:
        return False
    entry, bottom = rims
    if not _rim(entry, row["entry_mm"], diameter, axis):
        entry, bottom = bottom, entry
    if not (_rim(entry, row["entry_mm"], diameter, axis)
            and _rim(bottom, row["bottom_mm"], diameter, axis)):
        return False
    if rims_only:
        return True
    cone = bottom.get("cone")
    if not cone or not math.isclose(wall["area_mm2"], row["wall_area_mm2"], rel_tol=1e-6, abs_tol=1e-5):
        return False
    if not math.isclose(cone["area_mm2"], row["cone_area_mm2"], rel_tol=1e-6, abs_tol=1e-5):
        return False
    edges = cone["circular_rims"]
    if len(edges) != (2 if row["exit_mm"] else 1):
        return False
    if not _rim(edges[0], row["bottom_mm"], diameter, axis):
        edges = edges[::-1]
    return (_rim(edges[0], row["bottom_mm"], diameter, axis)
            and (not row["exit_mm"] or _rim(edges[1], row["exit_mm"], row["exit_diameter_mm"], axis)))


def match_drill_walls(plan, walls, *, rims_only=False):
    if not plan:
        raise ValueError("no drill targets")
    used, checks = set(), []
    for row in plan:
        hits = [i for i, wall in enumerate(walls) if _matches(row, wall, rims_only)]
        if len(hits) != 1 or hits[0] in used:
            raise ValueError(f"{row['group']}[{row['index']}]: expected one distinct drilled wall "
                             f"at depth {row['depth_mm']:g} mm" + ("" if rims_only else " with matching conical end"))
        used.add(hits[0])
        checks.append(dict(**row, wall_index=hits[0]))
    return dict(status="rims_only" if rims_only else "matched", drills=checks, production_release=False)

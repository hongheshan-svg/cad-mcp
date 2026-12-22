"""Sweep finite stepped tools past real STEP obstacles on each fixed axis."""
from ..plate_access import fit_order, head_conflicts, tool_axes
from ..selection_order import screening_only
from .step_pair import _bounds
from .translation import _box_gap, _distance

_EPS = 1e-6


def _hits(center, thickness, sign, start, end, radius, scene, gap):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    zero = (0.,)*3
    axis = gp_Ax2(gp_Pnt(*center, -sign*(thickness+start)), gp_Dir(0., 0., -sign))
    tool = BRepPrimAPI_MakeCylinder(axis, radius, end-start).Shape()
    bounds = _bounds(tool)
    hits = []
    for key, (shape, box) in scene.items():
        if _box_gap(bounds, box, zero, zero) > gap+_EPS:
            continue
        distance, overlap = _distance(tool, shape, zero)
        if distance <= gap+_EPS:
            hits.append(dict(member=key, gap_mm=distance, overlap_mm3=overlap))
    return hits


def _limit(check, length, resolution):
    """Longer coaxial cylinders contain all shorter ones. Never extrapolate beyond the tested length."""
    hits = check(length)
    if not hits:
        return dict(clear_to_mm=length, blocked_at_mm=None, limiting_members=[])
    low, high = 0., length
    while high-low > resolution:
        mid = (low+high)/2
        obstacles = check(mid)
        if obstacles:
            high, hits = mid, obstacles
        else:
            low = mid
    return dict(clear_to_mm=low or None, blocked_at_mm=high,
                limiting_members=[hit["member"] for hit in hits])


@screening_only
def screen_access(request, installation, access, thickness, shapes):
    axes = list(tool_axes(request, access))
    sign = 1 if installation.face == "top" else -1
    gap = installation.tool_gap_mm
    scene = {k: (shape, _bounds(shape)) for k, shape in shapes.items()}
    cache = {}

    def hits(index, start, end, radius):
        key = index, start, end, radius
        if key not in cache:
            cache[key] = _hits(axes[index]["center_mm"], thickness, sign, start, end, radius, scene, gap)
        return cache[key]

    base_holds = []
    collisions = head_conflicts(axes, gap)
    if collisions:
        base_holds.append("head_pair")
    for i, axis in enumerate(axes):
        head = hits(i, 0., axis["head_height_mm"], axis["head_radius_mm"])
        if head and "installed_head" not in base_holds:
            base_holds.append("installed_head")
        guide = installation.guides[axis["group"]]
        radius = guide.tool_radius_mm+axis["offset_mm"]
        limit = _limit(lambda length: hits(i, 0., length, radius), guide.tool_reach_mm, access.resolution_mm)
        axis.update(axis_id=i, head_obstructions=head, reference_radius_mm=radius, reference_limit=limit)

    candidates, feasible = {}, []
    for kit in access.kits:
        strokes = [list(kit.drivers[a["group"]].sweep(a["offset_mm"])) for a in axes]
        sequence = fit_order(axes, strokes, gap)
        obstructions = []
        for i, pieces in enumerate(strokes):
            for band, (start, end, radius) in enumerate(pieces):
                for hit in hits(i, start, end, radius):
                    obstructions.append(dict(axis_id=i, band=band, fitted_later=hit["member"] in access.later_members,
                                             **hit))
        holds = base_holds.copy()
        # The entire tip must clear the installed stack at the end of
        # withdrawal. A shorter stroke can leave the tool still engaged.
        engaged = [name for name, driver in kit.drivers.items()
                   if driver.start_mm+driver.withdrawal_mm <= access.heads[name].height_mm+gap+_EPS]
        if engaged:
            holds.append("insufficient_withdrawal")
        if sequence["cycle"]:
            holds.append("fastening_cycle")
        if any(not h["fitted_later"] for h in obstructions):
            holds.append("tool_path")
        stage = not holds
        service = not (engaged or obstructions or sequence["before"] or base_holds)
        if access.require_in_place and not service:
            holds.append("in_place_access")
        if not holds:
            feasible.append(kit.code)
        candidates[kit.code] = dict(basis=kit.basis, holds=holds, sequence=sequence, obstructions=obstructions,
                                    fastening_stage_clear=stage, independent_in_place_clear=service,
                                    swept_bands_mm=strokes, engaged_groups=engaged)
    return dict(basis=access.basis, axes=axes, head_conflicts=collisions, kits=candidates,
                later_members=access.later_members, require_in_place=access.require_in_place,
                feasible_kits=feasible, tool_gap_mm=gap, motion_authorized=False, drive_verified=False,
                scope="outside_plate_straight_stroke_only",
                unresolved=["驱动接口、强度、扭矩、承压和头部落座", "工具进入起始位和手部空间",
                            "螺钉装入、后续合装路径和整机运动", "实际工艺和检修顺序"])

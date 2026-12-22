"""Check a located upper plate, a preassembled transfer and independent bottom service."""
import math
from itertools import combinations

from ..ir.assembly_resolve import rotate_xyz
from ..jaw_contact import _patch
from ..jaw_pickup import _planes
from .arc_handling import _member
from .arc_slot import _body
from .channel_export import _solid
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _difference
from .step_pair import _bounds, _common, _mounted, _overlap
from .translation import _box_gap, _gap, check_translation


def _probe(q, diameter, lo, hi):
    return _cylinder((*q.pivot_mm, 0.), (0., 0., 1.), diameter/2, lo, hi)


def _contact(lower, upper, z):
    def faces(part, sign):
        return list(_planes(_mounted(part, rotate_xyz(-90, 0, 0)[:3]), sign, z))

    patch = _patch(faces(lower, 1), faces(upper, -1))
    x, height, neg_y = patch["center_mm"]
    if abs(height-z) > 1e-5:
        raise ValueError("contact does not lie on the registered plane")
    return dict(area_mm2=patch["area_mm2"], centroid_mm=[x, -neg_y, height])


def _seated(q, parts, plate):
    top = q.span_mm[1]
    if abs(_bounds(plate)[0][2]-top) > 1e-5:
        raise ValueError("plate must sit on the upper plane")
    # A centre measurement alone cannot exclude a missing shoulder, cross-hole
    # or reversed counterbore. Compare the entire declared cylindrical region.
    crop = _probe(q, q.socket.coupon_diameter_mm, top-1, _bounds(plate)[1][2]+1)
    local = _solid(_overlap(plate, crop)[1])
    difference = _difference(parts["Seat"], local)
    if not difference["same_solid"] or abs(_common(crop, plate)-difference["common_mm3"]) > 1e-5:
        raise ValueError("plate differs from the registered socket coupon")
    for name in ("Base", "Pivot", "Screw"):
        if _common(plate, parts[name]) or _common(parts[name], plate):
            raise ValueError("installed plate overlaps "+name)
    support = _contact(parts["Base"], plate, top)
    seat = _contact(parts["Pivot"], plate, top+q.socket.depth_mm)
    return dict(coupon_difference=difference, plate_support=support, pivot_shoulder=seat,
                sufficient=support["area_mm2"] >= q.installation.min_support_mm2)


def _sweep(q, diameter, start, end, fixed, clearance):
    """A complete coaxial cylinder swept from staging to the highest working position."""
    probe = _probe(q, diameter, start, end)
    readings = {}
    for key, shape in fixed.items():
        bound = _box_gap(_bounds(probe), _bounds(shape), (0.,)*3, (0.,)*3)
        if bound > clearance+1e-6:
            readings[key] = dict(gap_lower_mm=bound, overlap_mm3=0., clear=True)
            continue
        gap = _gap(probe, shape)
        overlap = max(_common(probe, shape), _common(shape, probe)) if gap <= 1e-6 else 0.
        readings[key] = dict(gap_mm=gap, overlap_mm3=overlap, clear=gap > clearance+1e-6 and not overlap)
    return dict(diameter_mm=diameter, span_mm=[start, end], required_mm=clearance, readings=readings,
                clear=all(v["clear"] for v in readings.values()))


def _search(search, check, required):
    # At the staging pose every tool is below all fixed shapes. Increasing
    # extension only removes occupied volume above that plane (tip <= barrel).
    lo, hi, samples = 0, search.steps+1, {}
    while hi-lo > 1:
        index = (lo+hi)//2
        length = index*search.step_mm
        ok = length >= required and check(length)["clear"]
        samples[index] = ok
        if ok:
            hi = index
        else:
            lo = index
    value = hi*search.step_mm if hi <= search.steps else None
    return dict(min_extension_mm=value, last_rejected_mm=lo*search.step_mm if lo else None,
                verified=check(value) if value is not None else None, steps_checked=len(samples),
                step_mm=search.step_mm, limit_mm=search.steps*search.step_mm, adopted=False)


def _lower(q, option, row, fixed, staging, margin):
    a, b = q.installation, q.screw
    top = q.span_mm[1]
    seat_high = top+q.socket.depth_mm+q.socket.depth_pm_mm
    shoulder = seat_high-row["floor_mm"][0]
    end = shoulder-a.head_min_mm
    first = staging-option.screw_length_mm-b.length_pm_mm-b.head_height_mm
    head = _sweep(q, b.head_diameter_mm[1], first, shoulder, fixed, margin)
    # The aperture in the guide is a controlled fit. Check the nominal swept
    # shaft there, independently of the greater clearance against neighbours.
    pin_start = staging-option.length_mm-q.length_pm_mm
    guide = _sweep(q, row["diameter_mm"], pin_start, top, {"Base": fixed["Base"]}, 0.)
    others = {k: v for k, v in fixed.items() if k != "Base"}
    low, high = _bounds(fixed["Base"])
    if low[2] < q.span_mm[0]-1e-5:
        below = _box(low[0]-1, high[0]+1, low[1]-1, high[1]+1, low[2]-1, q.span_mm[0])
        volume, projections = _overlap(fixed["Base"], below)
        if not volume:
            raise ValueError("unresolved structure below guide")
        from OCP.TopAbs import TopAbs_SOLID
        from .locator_walls import _items

        for i, solid in enumerate(_items(projections, TopAbs_SOLID, "Solid")):
            key = f"Base projection {i+1}"
            if key in others:
                raise ValueError("duplicate obstacle name: "+key)
            others[key] = solid
    pin = _sweep(q, row["diameter_limits_mm"][1]+2*q.radial_error_mm, pin_start, seat_high, others, margin)
    drivers, clear = {}, []
    for key, tool in a.drivers.items():
        issues = []
        offset = b.hole_error_mm+max(0., (q.socket.limits_mm[1]-row["diameter_limits_mm"][0])/2)
        tip_gap = (b.counterbore_mm-b.holes_pm_mm-tool.tip_mm)/2-offset
        if tip_gap < q.min_radial_clearance_mm:
            issues.append("tip_in_recess")
        # Only the slim tip may enter the counterbore. Stop the barrel below
        # the pin end, including head-height and depth extremes.
        recess_max = row["head_depth_mm"]+q.head_depth_pm_mm-a.head_min_mm
        extension_gap = tool.extension_mm-recess_max
        if extension_gap < a.clearance_mm:
            issues.append("barrel_at_pin")
        stem = _sweep(q, tool.tip_mm, first-tool.extension_mm, end, fixed, margin)
        def barrel_at(length):
            return _sweep(q, tool.barrel_mm, first-length-tool.barrel_length_mm,
                          end-length, fixed, margin)

        barrel = barrel_at(tool.extension_mm)
        for label, sweep in (("head", head), ("tip", stem), ("barrel", barrel)):
            if not sweep["clear"]:
                issues.append(label+"_path")
        drivers[key] = dict(tip_gap_mm=tip_gap, barrel_to_pin_mm=extension_gap,
                            stem=stem, barrel=barrel, issues=issues)
        if a.search and head["clear"] and stem["clear"] and "tip_in_recess" not in issues:
            drivers[key]["search"] = _search(a.search, barrel_at, recess_max+a.clearance_mm)
        if not issues:
            clear.append(key)
    return dict(staging_top_z_mm=staging, guide=guide, external_pin=pin, pin_clear=guide["clear"] and pin["clear"],
                screw_head=head, drivers=drivers, clear_drivers=clear, drive_engagement_verified=False)


def _entries(q, parts, plate, fixed, row, margin):
    a = q.installation
    others = {k: v for k, v in fixed.items() if k != "Base"}
    boxes = [_bounds(obstacle) for obstacle in fixed.values()]
    origin = (0., 0., 0.)
    paths = {}
    for prefit in (True, False):
        moving = {"Plate": plate}
        if prefit:
            moving.update(Pivot=parts["Pivot"], Screw=parts["Screw"])
        lowest = q.span_mm[1]-(row["projection_mm"][1] if prefit else 0.)
        rise = max(box[1][2] for box in boxes)-lowest+margin+1.
        side_z = q.side_lift_mm
        starts = {"top": [(0., 0., rise), origin]}
        for side in a.sides:
            axis, sign = "XY".index(side[1]), (1 if side[0] == "+" else -1)
            edge = max(sign*b[int(sign == 1)][axis] for b in boxes)
            trailing = min(sign*_bounds(obj)[int(sign == -1)][axis] for obj in moving.values())
            start = [0., 0., side_z]
            start[axis] = sign*(edge-trailing+margin+1.)
            starts[side] = [tuple(start), (0., 0., side_z), origin]
        for side, points in starts.items():
            # Base lies below the transfer plane. At the final vertical leg
            # the only protrusions are coaxial and inside the verified bore.
            gap = lowest+points[0][2]-q.span_mm[1]
            issues = []
            if side != "top" and gap <= max(margin, q.lift_clearance_mm):
                issues.append("insufficient_lift")
            if side != "top" and prefit and row.get("excluded_route"):
                issues.append("projection")
            travel = check_translation(moving, others, points, margin, 2048) if others else None
            if travel and travel["status"] != "clear":
                issues.append("neighbors:"+travel["status"])
            key = ("preassembled:" if prefit else "plate_first:")+side
            paths[key] = dict(approach=side, preassembled=prefit, offsets_mm=points, base_gap_mm=gap,
                              neighbor_travel=travel, issues=issues)
    return paths


def _base_tools(q, fixed, plate, parts, margin):
    """Compare top tool access before the plate arrives and after the pivot is secured."""
    from ..traverse_trial import _walls
    from .pivot_bore import _band

    if not q.installation.base_tools:
        return {}
    base = fixed["Base"]
    plane = q.span_mm[1]
    walls = _walls(base, 2)
    upper = {"Plate": plate, "Pivot": parts["Pivot"], "Screw": parts["Screw"]}
    height = max(_bounds(s)[1][2] for s in (*fixed.values(), plate))+margin+1
    results = {}
    for name, tool in q.installation.base_tools.items():
        at = [w for w in walls if math.dist(w[:2], tool.center_mm) <= 1e-5]
        if len(at) != 2:
            raise ValueError("expected one stepped hole for base tool "+name)
        inner, outer = sorted(at, key=lambda w: w[3])
        if (abs(outer[4]-plane) > 1e-5 or abs(inner[4]-outer[3]) > 1e-5
                or inner[2] >= outer[2] or abs(inner[3]-q.span_mm[0]) > 1e-5):
            raise ValueError("expected a top counterbore through the base at "+name)
        for w in at:
            _band(base, w[:2], w[3:], [w[2]/2]*2)
        tool_shape = _cylinder((*tool.center_mm, 0.), (0., 0., 1.), tool.diameter_mm/2, outer[3], height)
        issues = []
        if ((outer[2]-tool.diameter_mm)/2 < q.min_radial_clearance_mm
                or _common(tool_shape, base) or _common(base, tool_shape)):
            issues.append("tool_does_not_fit")
        for key, obj in fixed.items():
            if key != "Base" and _gap(tool_shape, obj) <= margin:
                issues.append("fixed:"+key)
        blocked = {}
        for key, obj in upper.items():
            gap = _gap(tool_shape, obj)
            if gap <= margin:
                blocked[key] = dict(gap_mm=gap, overlap_mm3=_common(tool_shape, obj))
        before = not issues
        if blocked and tool.access == "in_place":
            issues.append("in_place_access_required")
        results[name] = dict(center_mm=tool.center_mm, counterbore_mm=outer[2], depth_mm=plane-outer[3],
                             bore_mm=inner[2], tool_diameter_mm=tool.diameter_mm,
                             clear_before=before, clear_after=before and not blocked, blocked_by=blocked,
                             requires_prior_access=before and bool(blocked), issues=issues)
    return results


def plan_installation(q, load, parts, option, row, *, _capture=None):
    a = q.installation

    def place(ref):
        shape, shells = _body(load(ref.part), "Z")
        return _mounted(shape, ref.pose[:3], copy=False), dict(sha256=ref.part.sha256, pose=ref.pose, ignored_shells=shells)

    plate, source = place(a.plate)
    contact = _seated(q, parts, plate)
    fixed, neighbors = {"Base": parts["Base"]}, {}
    for name, ref in a.neighbors.items():
        fixed[name], neighbors[name] = place(ref)
    for left, right in combinations(fixed, 2):
        if _common(fixed[left], fixed[right]) or _common(fixed[right], fixed[left]):
            raise ValueError(f"fixed obstacles overlap: {left}/{right}")
    guard = 2*max(_member("member", item)[1]["tolerance_mm"] for item in (
        plate, parts["Pivot"], parts["Screw"], *fixed.values()))
    margin = a.clearance_mm+guard
    staging = min(_bounds(item)[0][2] for item in fixed.values())-margin-1.
    lower = _lower(q, option, row, fixed, staging, margin)
    entries = _entries(q, parts, plate, fixed, row, margin)
    tools = _base_tools(q, fixed, plate, parts, margin)
    candidates = []
    for name, route in entries.items():
        route["issues"].extend("base_access:"+k for k, v in tools.items() if v["issues"])
        if not contact["sufficient"]:
            route["issues"].append("insufficient_support")
        if not route["preassembled"]:
            if not lower["pin_clear"]:
                route["issues"].append("pin_path")
            if not lower["clear_drivers"]:
                route["issues"].append("driver_path")
        if not route["issues"]:
            candidates.append(name)
            route["reverse_offsets_mm"] = list(reversed(route["offsets_mm"]))
    installed = None
    if candidates and _capture is not None:
        _capture.update(Plate=plate, Pivot=parts["Pivot"], Screw=parts["Screw"])
        _capture.update({"Fixed/"+k: shape for k, shape in fixed.items()})
    if candidates and a.include_step:
        from ..feed_index import _scene
        from .bench_export import ChangedVolume

        models = {"Plate": plate, "Pivot": parts["Pivot"], "Screw": parts["Screw"]}
        models.update({"Fixed/"+k: shape for k, shape in fixed.items()})
        try:
            installed = _scene(models)
        except ChangedVolume:
            # Preserve the plate's analytic source surfaces and its local
            # precision context. Repeat all bounds, volume and Boolean checks.
            installed = _scene(models, preserve_first=load(a.plate.part))
            installed["preserved_plate_sha256"] = a.plate.part.sha256
    return dict(basis=a.basis, plate=source, neighbors=neighbors, seating=contact, base_tools=tools,
                before_plate=[k for k, v in tools.items() if v["requires_prior_access"]],
                tolerance_guard_mm=guard, bottom_service=lower, routes=entries, geometric_routes=candidates,
                motion_authorized=False, production_release=False, grip_verified=False,
                pending=["holding_and_fall_protection", "tool_drive_fit", "thread_and_torque",
                         "actual_fasteners_and_configurations", "unlisted_obstacles"]), installed

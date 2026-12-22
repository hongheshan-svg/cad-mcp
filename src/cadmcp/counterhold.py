"""Static rod counterhold paired with a swinging nut gauge, in mounted rod-axis coordinates."""
import math
from copy import deepcopy
from pathlib import Path

from .ir import AssemblySpec
from .ir.assembly_resolve import euler_xyz
from .jaw_contact import _difference
from .learn.step_pair import _bounds, _mounted
from .learn.translation import _distance
from .locknut_access import EPS, _blank, _flats, _land, _pose, _spec


def _catalog(q, holder, access, rod):
    rows = []
    for code, candidate in holder.candidates.items():
        matched = False
        for role, tool, report, grip in (("rod", holder, rod, holder.rod_grip_mm),
                                         ("nut", q, access, holder.nut_grip_mm)):
            if abs(candidate.size_mm-report["across_mm"]) > EPS:
                continue
            matched = True
            reasons = []
            if candidate.thickness_mm+2*tool.clearance_mm+EPS >= report["height_mm"]:
                reasons.append("axial_room")
            for field in ("width_mm", "length_mm", "thickness_mm"):
                if getattr(candidate, field) > getattr(tool, field)+EPS:
                    reasons.append("exceeds_gauge_"+field)
            if candidate.length_mm <= grip+tool.nose_mm:
                reasons.append("grip_beyond_length")
            rows.append(dict(code=code, role=role, issues=reasons, **candidate.model_dump(), currency=holder.currency,
                             listed_dimensions_only=True, purchase_authorized=False))
        if not matched:
            rows.append(dict(code=code, role=None, issues=["nominal_size"], **candidate.model_dump(),
                             currency=holder.currency, listed_dimensions_only=True, purchase_authorized=False))
    return rows


def _pair_bounds(q, holder, separation, rod_deg, nut_deg):
    """Axial slabs and projected grip-to-strip gaps, valid for either order of straight insertion.

    Distance to the other infinite centreline is a lower bound for distance to
    any part of its finite length. Outward translation can only increase it.
    """
    angle = max(0., abs(math.remainder(nut_deg-rod_deg, 180.))-q.swing_deg)
    sine = math.sin(math.radians(angle))
    radius = holder.grip_radius_mm

    def gap(grip, other):
        return math.hypot(max(0., separation-other.thickness_mm/2),
                          max(0., grip*sine-other.width_mm/2))-radius

    return dict(tool_to_tool=separation-(holder.thickness_mm+q.thickness_mm)/2,
                rod_grip_to_nut_tool=gap(holder.rod_grip_mm, q),
                nut_grip_to_rod_tool=gap(holder.nut_grip_mm, holder),
                grip_to_grip=math.hypot(separation, max(holder.rod_grip_mm, holder.nut_grip_mm)*sine)-2*radius)


def _grip_path(origin, angle, grip, radius, tool, swing, boxes):
    """Prove a sphere clears the surrounding solid boxes during radial withdrawal and swing."""
    queue = [(angle-swing, angle+swing, grip, grip), (angle, angle, grip, grip+tool.withdrawal_mm)]
    lower = math.inf
    for _ in range(256):
        if not queue:
            return dict(status="clear", lower_mm=lower)
        a, b, r, s = queue.pop()
        mid, dist = (a+b)/2, (r+s)/2
        drift = (s-r)/2+2*dist*math.sin(math.radians(b-a)/4)
        p = (origin[0], origin[1]+dist*math.cos(math.radians(mid)), origin[2]+dist*math.sin(math.radians(mid)))
        gap, name = min((math.hypot(*(max(0., l-x, x-h) for l, x, h in zip(lo, p, hi)))-radius, k)
                        for k, (lo, hi) in boxes.items())
        if gap <= tool.clearance_mm+EPS or (drift < EPS and gap-drift <= tool.clearance_mm+EPS):
            return dict(status="unresolved", obstacle=name, angle_deg=mid, reach_mm=dist)
        if gap-drift > tool.clearance_mm+EPS:
            lower = min(lower, gap-drift)
        else:
            queue.extend([(a, mid, r, dist), (mid, b, dist, s)])
    return dict(status="unresolved", reason="budget")


def screen_pair(q, access, nut, scene, diameter, saved=None):
    holder = q.counterhold
    if holder.part_no.casefold() == q.part_no.casefold():
        raise ValueError("give each gauge an independent part number")
    rod = scene["Rod"]
    yz = access["axis_mm"][1:]
    across, flats = _flats(rod, yz, rod=True)
    limits = [_bounds(f) for _, _, f in flats]
    start = max(lo[0] for lo, _ in limits)
    end = min(hi[0] for _, hi in limits)
    origin = [(start+end)/2, *yz]
    opening = across+holder.opening_allowance_mm
    issues = []
    result = dict(status="hold", scope="fixed_rod_and_planar_nut_swing", issues=issues,
                  axis_mm=origin, across_mm=across, opening_mm=opening, flat_limits_mm=[start, end],
                  height_mm=end-start, directions=[], pairs=[], saved_verified=False, purchase_authorized=False,
                  torque_verified=False, production_release=False, motion_authorized=False,
                  actual_wrench_profile_verified=False, human_access_verified=False)
    result["catalog"] = _catalog(q, holder, access, result)
    if access["issues"]:
        issues.append("nut_access")
    if end >= _bounds(nut)[0][0] or holder.thickness_mm+2*holder.clearance_mm+EPS >= end-start:
        issues.append("rod_flat_axial_room")
    if opening+EPS >= min(diameter, holder.width_mm):
        issues.append("rod_opening_too_large")
    if (min(holder.nose_mm, holder.throat_mm) <= diameter/2+holder.clearance_mm+EPS
            or holder.length_mm <= holder.nose_mm+holder.throat_mm
            or holder.withdrawal_mm <= holder.nose_mm+diameter/2+EPS):
        issues.append("invalid_rod_reach")
    for tool, grip in ((holder, holder.rod_grip_mm), (q, holder.nut_grip_mm)):
        if not tool.throat_mm < grip < tool.length_mm-tool.nose_mm:
            issues.append("grip_outside_handle")
    if issues:
        return result
    if saved is not None:
        difference = _difference(_blank(holder, opening), saved)
        if difference > EPS:
            raise ValueError("counterhold gauge differs from the required profile")
        result.update(saved_verified=True, difference_mm3=difference)
    result["specs"] = _spec(holder, opening, rod=True)
    area = holder.required_land_mm*holder.thickness_mm
    lands = [_land(holder, origin, a, across, f) for a, _, f in flats]
    result["land_areas_mm2"] = lands
    if any(abs(v-area) > EPS for v in lands):
        issues.append("incomplete_rod_flats")
        return result
    obstacles = dict(scene, Nut=nut)
    boxes = {k: _bounds(obj) for k, obj in obstacles.items()}
    delta = abs(access["axis_mm"][0]-origin[0])
    swept = _blank(holder, opening, holder.withdrawal_mm)
    grips = {a: _grip_path(access["axis_mm"], a, holder.nut_grip_mm, holder.grip_radius_mm,
                           q, q.swing_deg, boxes) for a in access["bidirectional_deg"]}
    for a, _, _ in flats:
        placement = _pose(holder, origin, a)
        movement = _mounted(swept, placement[:3])
        blocked = []
        for key, obj in obstacles.items():
            gap, _ = _distance(movement, obj, (0., 0., 0.))
            if gap <= (0. if key == "Rod" else holder.clearance_mm)+EPS:
                blocked.append(key)
        hand = _grip_path(origin, a, holder.rod_grip_mm, holder.grip_radius_mm, holder, 0, boxes)
        result["directions"].append(dict(rod_deg=a, obstructions=blocked, grip=hand, place=dict(
            offset=[r[3] for r in placement[:3]], rotate=euler_xyz(placement))))
        for b, grip in grips.items():
            bounds = _pair_bounds(q, holder, delta, a, b)
            angle = math.radians(b-a)
            seated = math.hypot(delta, holder.rod_grip_mm-holder.nut_grip_mm*math.cos(angle),
                                holder.nut_grip_mm*math.sin(angle))-2*holder.grip_radius_mm
            clear = (not blocked and hand["status"] == grip["status"] == "clear"
                     and min(bounds.values()) > max(q.clearance_mm, holder.clearance_mm)+EPS)
            result["pairs"].append(dict(rod_deg=a, nut_deg=b, nut_grip=grip, lower_bounds_mm=bounds,
                                        seated_grip_gap_mm=seated, clearance_proven=clear))
    if not any(r["clearance_proven"] for r in result["pairs"]):
        issues.append("no_proven_pair")
    return result


def paired_trial(q, key, base, access, result, records, overlap, continuous):
    from .traverse_bridge import _capture

    holder = q.counterhold
    request = getattr(holder, key)
    if not access["saved_verified"] or not result["saved_verified"]:
        raise ValueError("verify both saved gauges before assembling")
    if not any(p["clearance_proven"] and (p["rod_deg"], p["nut_deg"]) == (request.rod_deg, request.nut_deg)
               for p in result["pairs"]):
        raise ValueError("choose a screened two-gauge combination")
    asm, files = deepcopy(base["assembly"]), dict(base["files"])
    for label, ref, rows, field, angle in (
            ("Gauge", q.saved, access["directions"], "angle_deg", request.nut_deg),
            ("Counter", holder.saved, result["directions"], "rod_deg", request.rod_deg)):
        name = Path(ref.native).name
        if name.casefold() in {f.casefold() for f in files} or ref.native_sha256 in {v["sha256"] for v in files.values()}:
            raise ValueError("need distinct gauge and component identities")
        placement, = [d["place"] for d in rows if d[field] == angle]
        files[name] = dict(sha256=ref.native_sha256, configuration=ref.configuration)
        asm["components"].append(dict(id=label, source="file:"+name, place=dict(mode="fixed", **placement)))
    asm.update(name="Counterhold"+key.title(), title="锁母反扭双检具试装", part_no=holder.part_no+"-"+key.upper())
    plan = dict(assembly=AssemblySpec(**asm).model_dump(mode="json"), files=files, status="hold", production_release=False,
                guide_overlap_mm3=base["guide_overlap_mm3"], rod_intersection_box_mm=base["rod_intersection_box_mm"],
                readback=None)
    if request.readback:
        check = _capture(plan, request.readback, records, overlap, continuous)
        if (not check["guide_consistent"] or not check["drive_bridge_box_consistent"]
                or not check["drive_bridge_volume_consistent"] or check["other_interferences"]):
            raise ValueError("unexpected interference in counterhold trial")
        plan["readback"] = check
    return plan

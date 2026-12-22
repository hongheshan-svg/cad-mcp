"""Assemble a trial mating plate and check moving envelopes against registered solids."""
import math

from ..arc_mate import plate_job, size_plate
from ..feed_index import _scene
from ..ir.assembly_resolve import translate
from ..selection_order import screening_only
from ..standards import tapped_size
from .arc_slot import _body, inspect_arc_slots
from .arc_washer import _sweep, inspect_washers
from .channel_export import _solid
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _common, _mounted, _volume
from .translation import _gap


def _prism(q, pin, reach, start, end):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec

    x, y = (a-b for a, b in zip(pin.center_mm, q.pivot_mm))
    zero = math.atan2(y, x)
    a, b = [zero+math.radians(deg) for deg in q.required_deg]
    area = _sweep(q.pivot_mm, math.hypot(x, y), a, b, start, reach)
    return _solid(BRepPrimAPI_MakePrism(area, gp_Vec(0., 0., end-start)).Shape())


def _vertical(point, radius, lo, hi):
    return _solid(_cylinder((*point, 0.), (0., 0., 1.), radius, lo, hi))


def _access(q, body, others, pattern, reach, seat, top):
    """The whole lower tool column is reserved at every angle, including intermediate positions."""
    result, issues = [], []
    for pin in pattern.pins:
        column = _prism(q, pin, reach, seat-q.tools_clear_mm, seat)
        shaft = _prism(q, pin, pin.max_diameter_mm/2+q.allowance_mm, seat, top)
        # The base supports the washer at the seat. A coincident face here is expected.
        if _common(body, column) or _common(body, shaft):
            issues.append("base_obstructs:"+pin.name)
        for key, shape in others.items():
            gap = min(_gap(column, shape), _gap(shaft, shape))
            overlap = _common(column, shape)+_common(shaft, shape) if gap < 1e-6 else 0.
            result.append(dict(pin=pin.name, neighbor=key, gap_mm=gap, envelope_overlap_mm3=overlap))
            if gap <= 1e-6:
                issues.append("neighbor_access:"+key+":"+pin.name)
    return result, issues


def _upper_land(q, kit, row, pattern, body, slots):
    # Use disjoint inscribed annuli of real material around the tapped holes.
    # Keep the largest opening (thread major diameter) out of the credited area.
    w, h = row["size_mm"]
    xy = row["centers_mm"]
    radius = min(min(w/2-abs(x), h/2-abs(y), math.hypot(x, y)-q.bore_mm/2,
                     *(math.dist((x, y), p)/2 for p in xy if tuple(p) != (x, y))) for x, y in xy)
    diameter = min(kit.washer_outer_mm, 2*(radius-q.allowance_mm))
    return inspect_washers(body, slots, pattern, diameter, tapped_size(kit.thread)[0]+2*q.allowance_mm,
                           side="+Z")


def _blank(q, kit, row, h):
    """Constant section of the plate, also valid for the union of all positions in a Z slide."""
    x, y = (s/2 for s in row["size_mm"])
    plate = _box(-x, x, -y, y, 0., h)
    drill = tapped_size(kit.thread)[1]
    positions = [(0., 0., q.bore_mm)] + [(u, v, drill) for u, v in row["centers_mm"]]
    for u, v, d in positions:
        plate = _solid(_cut_shape(plate, _vertical([u, v], d/2, -1., h+1.)))
    return plate, positions


def _plate(q, kit, row, part):
    plate, positions = _blank(q, kit, row, q.thickness_mm)
    actual = [(inst.uv[0], inst.uv[1], group.drill) for group in part.holes for inst in group.instances]
    if (len(actual) != len(positions) or any(math.dist(a, b) > 1e-6 for a, b in zip(actual, positions))
            or not all(group.through for group in part.holes)):
        raise ValueError("resolved plate bores differ from the arc pattern")
    if not math.isclose(_volume(plate), part.volume_mm3, rel_tol=1e-8, abs_tol=1e-5):
        raise ValueError("arc plate differs from the resolved part")
    return plate


def _top_land(q, kit, row):
    """Exclude edge error and the major diameter, not just the modeled tap drill."""
    x, y = (s/2-q.allowance_mm for s in row["size_mm"])
    land = _box(-x, x, -y, y, -q.thickness_mm, 0.)
    holes = [(0., 0., q.bore_mm)] + [(a, b, tapped_size(kit.thread)[0]) for a, b in row["centers_mm"]]
    for a, b, diameter in holes:
        tool = _vertical([a, b], diameter/2+q.allowance_mm, -q.thickness_mm-1., 1.)
        land = _solid(_cut_shape(land, tool))
    return land


def _entry(q, kit, row, body, others, top, tools):
    # The envelope includes every attitude during adjustment. Its failure
    # alone cannot establish a physical clash with the zero-angle plate.
    reach = math.hypot(*row["size_mm"])/2+q.allowance_mm
    bounds = {name: _bounds(s) for name, s in others.items()}
    high = max([top, *(b[1][2] for b in bounds.values())])
    vertical = _vertical(q.pivot_mm, reach, top-q.axial_loss_mm, high+q.thickness_mm+1.)
    blocked = [name for name, s in others.items() if bounds[name][1][2] >= top-q.axial_loss_mm
               and _gap(vertical, s) <= 1e-6]
    info = dict(radius_mm=reach, above_unproven=blocked, axial_sweep_overlap_mm3={},
                side_routes={}, clear_sides=[], motion_authorized=False)
    if not blocked and not tools:
        return info
    if blocked:
        sweep, _ = _blank(q, kit, row, high-top+q.thickness_mm+1.)
        placed = _mounted(sweep, translate(*q.pivot_mm, top)[:3])
        info["axial_sweep_overlap_mm3"] = {name: _common(placed, others[name]) for name in blocked}
    lift = q.side_entry_lift_mm
    if lift is None:
        return info
    # Final descent and full rotation at the seat must both fit. The base itself
    # ends at top and is the intentional contact, checked independently in _trial.
    landing = _vertical(q.pivot_mm, reach, top-q.axial_loss_mm, top+lift+q.thickness_mm+q.axial_loss_mm)
    info["landing_gaps_mm"] = {name: _gap(landing, s) for name, s in others.items()}
    if any(gap <= 1e-6 for gap in info["landing_gaps_mm"].values()):
        return info
    if tools:
        from .top_transfer import contact_report, top_transfer

        plate, _ = _blank(q, kit, row, q.thickness_mm)
        land = _top_land(q, kit, row)
        contact = contact_report(q.handling, tools, land, q.thickness_mm)
        info["top_contact"] = contact
        if not contact["passed"]:
            return info
        fixed = {"Base": body, **{"Fixed_"+name: item for name, item in others.items()}}
        extents = [_bounds(item) for item in tools.values()]
    # For horizontal insertion the swept stock, with all holes filled, encloses
    # the entire straight move. Start beyond every registered fixed solid.
    boxes = [_bounds(body), *bounds.values()]
    half = [size/2+q.allowance_mm for size in row["size_mm"]]
    x, y = q.pivot_mm
    z = top+lift
    for index, axis in enumerate("XY"):
        for sign in (-1, 1):
            side = ("+" if sign > 0 else "-")+axis
            if tools and side not in q.handling.sides:
                continue
            far = max(sign*b[int(sign > 0)][index] for b in boxes)
            start = [x, y, z]
            offset = half[index]
            if tools:
                trailing = max(-sign*b[int(sign < 0)][index] for b in extents)
                offset = max(offset, trailing+q.handling.clearance_mm)
            start[index] = sign*(max(sign*start[index], far)+offset+1.)
            move = _box(min(start[0], x)-half[0], max(start[0], x)+half[0],
                        min(start[1], y)-half[1], max(start[1], y)+half[1],
                        z-q.axial_loss_mm, z+q.thickness_mm+q.axial_loss_mm)
            gaps = {name: _gap(move, s) for name, s in others.items()}
            least = min([lift-q.axial_loss_mm, *gaps.values(), *info["landing_gaps_mm"].values()])
            centers = [start, [x, y, z], [x, y, top]]
            route = dict(bottom_centers_mm=centers, slide_gaps_mm=gaps, reserve_mm=least)
            info["side_routes"][side] = route
            if least <= 1e-6:
                continue
            if tools:
                route["handling"] = top_transfer(q.handling, tools, plate, fixed, centers)
                if not route["handling"]["passed"]:
                    continue
            info["clear_sides"].append(side)
    return info


def _trial(q, key, pattern, row, slots, body, others, load, tools):
    kit = q.kits[key]
    part, checks, job = plate_job(q, kit, row)
    row["rules"] = checks
    if not checks["passed"] or any(f["rule"] == "R002" for f in checks["findings"]):
        row["issues"].append("part_or_drawing_rules")
        return None
    plate = _plate(q, kit, row, part)
    bottom, top = slots[0]["span_mm"]
    pose = translate(*q.pivot_mm, top)
    mounted = _mounted(plate, pose[:3])
    objects = dict(Base=body, Plate=mounted)
    objects.update({"Fixed_"+k: v for k, v in others.items()})
    if _common(body, mounted) or any(_common(mounted, v) for v in others.values()):
        raise ValueError("fitted plate contradicts the insertion envelope")
    built = None
    if q.built:
        actual, shells = _body(load(q.built), "Z")
        if shells:
            raise ValueError("unexpected extra shells on exported plate")
        built = _difference(plate, actual)
        if not built["same_solid"]:
            row["issues"].append("built_plate_mismatch")
            row["built"] = built
            return None
    # The pickup is removed before the fasteners go in. Keep the two stages separate.
    pickup = {}
    if tools:
        fixtures = {"Tool_"+name: _mounted(shape, pose[:3]) for name, shape in tools.items()}
        pickup["before_release"] = _scene({**objects, **fixtures})
    # No fictitious threads. Stop each shank gauge at the upper interface;
    # the pilot and the penetration calculation remain independent evidence.
    bearing = bottom-kit.washer_thickness_mm
    for pin in pattern.pins:
        xy = pin.center_mm
        washer = _vertical(xy, kit.washer_outer_mm/2, bearing, bottom)
        washer = _solid(_cut_shape(washer, _vertical(xy, kit.washer_inner_mm/2, bearing-1, bottom+1)))
        objects["Washer_"+pin.name] = washer
        objects["Head_"+pin.name] = _vertical(xy, kit.head_diameter_mm/2, bearing-kit.head_height_mm, bearing)
        objects["Gauge_"+pin.name] = _vertical(xy, pin.max_diameter_mm/2, bearing, top)
    return dict(key=key, job=job, pose=pose, plate=_scene({"ArcMate": plate}), scene=_scene(objects),
                built=built, hardware="head_and_unthreaded_gauges_to_mating_face_only",
                production_release=False, native_verified=False, **pickup)


@screening_only
def design_arc_mate(q, load):
    body, extra = _body(load(q.source), "Z")
    measured = inspect_arc_slots(body)
    slots = measured["slots"]
    if (measured["unresolved"] or not 2 <= len(slots) <= 12
            or any(math.dist(s["span_mm"], slots[0]["span_mm"]) > 1e-6 for s in slots)):
        raise ValueError("require 2 to 12 fully verified slots on one pair of Z planes")
    bottom, top = slots[0]["span_mm"]
    if abs(_bounds(body)[1][2]-top) > 1e-6:
        raise ValueError("source projects above the mating plane")
    others = {}
    report = dict(status="hold", source_sha256=q.source.sha256, source_extra_shells=extra, slots=slots,
                  neighbors={}, candidates={}, trial=None, motion_authorized=False,
                  pending=["actual_pose_and_pivot", "tolerance_and_flatness", "thread_and_tip",
                           "preload_and_strength", "installation_sequence", "adjacent_assembly", "native_delivery"])
    for key, ref in q.neighbors.items():
        shape, shells = _body(load(ref.part), "Z")
        placed = _mounted(shape, ref.pose[:3])
        if _common(body, placed) or any(_common(v, placed) for v in others.values()):
            raise ValueError("overlapping fixed bodies: "+key)
        others[key] = placed
        report["neighbors"][key] = dict(sha256=ref.part.sha256, extra_shells=shells, pose=ref.pose)
    tools = {}
    if q.handling:
        from .top_transfer import load_tools

        tools = load_tools(q.handling, load)
        report["handling_tools"] = {k: dict(sha256=v.part.sha256, pose=v.pose)
                                    for k, v in q.handling.tools.items()}
        report["pending"].extend(["tool_retention", "grip_load_and_loss", "stationary_release"])
    eligible, geometry = {}, {}
    for key, kit in q.kits.items():
        pattern, row = size_plate(q, kit, slots)
        report["candidates"][key] = row
        if not row["travel"]["required_interval_covered"]:
            continue
        # Axial lengths do not affect the reserved full-depth column or
        # planar seat regions. Share only within this invocation and pivot.
        signature = (kit.thread, tuple(map(tuple, row["centers_mm"])), row["access_radius_mm"],
                     kit.washer_outer_mm, kit.washer_inner_mm, kit.float_mm)
        try:
            if signature not in geometry:
                washer = inspect_washers(body, slots, pattern, kit.washer_outer_mm, kit.washer_inner_mm,
                                         float_mm=kit.float_mm)
                upper = _upper_land(q, kit, row, pattern, body, slots)
                access = _access(q, body, others, pattern, row["access_radius_mm"], bottom, top)
                entry = _entry(q, kit, row, body, others, top, tools)
                geometry[signature] = washer, upper, access, entry
            washer, upper, (access, problems), entry = geometry[signature]
            row["washer"] = washer
            if not washer["passed"] or washer["min_area_lower_mm2"] < q.min_area_mm2:
                row["issues"].append("washer_support")
            row["upper_land"] = upper
            if not upper["passed"]:
                row["issues"].append("plate_support")
            row["entry"] = entry
            row["plate_entry_radius_mm"] = entry["radius_mm"]
            if not entry["clear_sides"]:
                row["issues"].extend("plate_entry_unproven:"+name for name in entry["above_unproven"])
                if tools:
                    row["issues"].append("handling_unproven")
            row["access"] = access
            row["issues"].extend(problems)
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            row["issues"].append("geometry_unresolved")
            row["reason"] = str(exc)
        if not row["issues"]:
            eligible[key] = pattern
    report["geometric_candidates"] = list(eligible)
    if q.reference_pattern:
        from ..arc_reference import compare_reference

        report["reference"] = compare_reference(q, slots, report["candidates"])
        report["pending"].append("existing_interfaces_and_replacement")
    key = q.trial_key or (next(iter(eligible)) if len(eligible) == 1 else None)
    if key in eligible:
        if report["candidates"][key]["entry"]["clear_sides"]:
            report["pending"].extend(["side_start_space", "handling_fixture", "support_before_seating"])
        report["trial"] = _trial(q, key, eligible[key], report["candidates"][key], slots, body, others, load, tools)
    if not report["trial"]:
        report["reason"] = "choose_trial" if key is None and eligible else "trial_withheld"
    return report

"""Screen a flat-jaw handoff to a side-fed blade in the registered X-pin frame."""
import math

from ..clevis_design import jaw_screen
from .paired_span import _distance_bound
from .pitch_link import EPS, _walls
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_solids
from .step_pair import _bounds, _common


def _bearing(shape, yz, diameter, inside, side):
    spans = {tuple(round(side*v, 6) for v in (span if side > 0 else reversed(span)))
             for center, d, span in _walls(shape, 0, inside)
             if abs(d-diameter) < EPS and math.dist(center, yz) < EPS}
    return sorted(spans)


def _route(models, bounds, access, path, entry, tool):
    sign = path["side"]
    approach = entry["from_side_y"]
    y, z = yz = access["axis_yz_mm"]
    d = access["diameter_mm"]
    radius = d/2
    margin = tool.margin_mm
    issues = []
    result = dict(side=sign, from_y=approach, tool=tool.name, issues=issues,
                  geometry_clear=False, installation_verified=False)
    pin = models["axle"]
    ears = _bearing(models["anchor"], yz, d, True, sign)
    lands = _bearing(pin, yz, d, False, sign)
    if len(ears) != 2 or ears[0][1] >= ears[1][0]:
        issues.append("ambiguous_lug_walls")
        return result
    far, near = ears
    bridge = [(a, b) for a, b in lands if a <= far[1]+EPS and b >= near[1]-EPS]
    if len(bridge) != 1 or tool.far_engagement_mm > far[1]-far[0]:
        issues.append("no_continuous_bearing")
        return result
    # Require a full-diameter band across both ear bores and the rod at handoff.
    # Do not count a pin tip beyond an intervening retaining groove.
    shift = far[1]-tool.far_engagement_mm-bridge[0][0]
    tail = max(sign*v[0] for v in _bounds(pin))
    initial = max(sign*v for v in path["staged_pin_x_mm"])-tail
    grip = tail-tool.tail_setback_mm-tool.jaw_width_mm, tail-tool.tail_setback_mm
    if not EPS < shift < initial-EPS or grip[0]+shift <= near[1]+margin:
        issues.append("insufficient_handoff_space")
    if tool.tail_setback_mm <= 2*margin or tool.backoff_mm <= margin or tool.open_per_side_mm <= margin:
        issues.append("insufficient_tool_separation")
    if not any(a <= grip[0]-margin and b >= grip[1]+margin for a, b in lands):
        issues.append("jaw_over_groove_or_tip")
    if tool.pad_radius_mm+margin >= radius:
        issues.append("pad_too_large")
    edge = max(approach*v[1] for pair in bounds.values() for v in pair)
    if approach*y+tool.reach_mm <= edge+margin:
        issues.append("tool_reach")
    if issues:
        return result

    def filled(a, b, r):
        band = _cylinder((0., y, z), (sign, 0., 0.), r, a, b)
        return not _cut_solids(band, pin)

    if not filled(*grip, radius) or not filled(bridge[0][0], near[1]-shift, radius):
        issues.append("non_solid_bearing")
    if not filled(tail-min(.1, tool.tail_setback_mm/2), tail, tool.pad_radius_mm+margin):
        issues.append("unsupported_end_pad")
    if issues:
        return result

    # Every motion is linear along a single axis. Bounding each pair of end
    # boxes encloses the *whole* sweep including opening and retraction.
    phases = []
    pad = tool.pad_radius_mm
    outside = max(approach*entry["start_y_mm"], edge+pad+margin+1.)*approach

    def sweep(name, x, zspan, cross):
        lo, hi = sorted(sign*v for v in x)
        y0, y1 = y-approach*pad, (outside if cross else y)+approach*tool.reach_mm
        box = ([lo-margin, min(y0, y1)-margin, z+min(zspan)-margin],
               [hi+margin, max(y0, y1)+margin, z+max(zspan)+margin])
        shape = _box(*(v for pair in zip(*box) for v in pair))
        blocked = sorted(k for k, b in bounds.items() if _distance_bound(box, b) <= EPS
                         and _common(shape, models[k]) > 0)
        phases.append(dict(phase=name, bounds_mm=box, obstacles=blocked))
        if blocked:
            issues.append(name)

    for sense, label in ((1, "upper"), (-1, "lower")):
        closed = sense*radius, sense*(radius+tool.jaw_thickness_mm)
        opened = sense*radius, sense*(radius+tool.jaw_thickness_mm+tool.open_per_side_mm)
        sweep(label+"_feed", (grip[0]+initial, grip[1]+initial), closed, True)
        sweep(label+"_advance", (grip[0]+shift, grip[1]+initial), closed, False)
        sweep(label+"_release", (grip[0]+shift, grip[1]+shift), opened, True)

    # Stage the blade before opening the jaws, push only after both have
    # withdrawn. The blade face backs off before the transverse return.
    reach = tool.backoff_mm+tool.blade_thickness_mm
    sweep("blade_entry", (tail+shift+tool.backoff_mm, tail+shift+reach), (-pad, pad), True)
    sweep("blade_push", (tail, tail+shift+reach), (-pad, pad), False)
    sweep("blade_return", (tail+tool.backoff_mm, tail+reach), (-pad, pad), True)
    result.update(geometry_clear=not issues, phases=phases, start_y_mm=outside,
                  initial_dx_mm=sign*initial, handoff_dx_mm=sign*shift,
                  grip_x_mm=sorted(sign*(u+shift) for u in grip),
                  blade_contact_x_mm=sign*(tail+shift), end_x_mm=sign*tail,
                  far_engagement_mm=tool.far_engagement_mm, release_gap_mm=grip[0]+shift-near[1])
    return result


def screen_tools(models, access, tools, case=None):
    """Enumerate only registered bare-pin approaches. No friction or force credit."""
    bounds = {k: _bounds(v) for k, v in models.items() if k != "axle"}
    rows = [_route(models, bounds, access, path, entry, tool)
            for tool in tools for path in access["paths"] for entry in path.get("transverse", [])
            if entry["envelope_clear"] and not path["pin_blocked"]]
    candidates = [i for i, row in enumerate(rows) if row["geometry_clear"]]
    loads = {tool.name: jaw_screen(tool, case) for tool in tools}
    screened = [i for i in candidates if not loads[rows[i]["tool"]]["issues"]]
    return dict(routes=rows, candidate_indices=candidates, obstacle_count=len(bounds),
                jaw_checks=loads, screened_indices=screened,
                issues=[] if screened else ["jaw_load_unproven" if candidates else "no_screened_handoff"],
                pending=["grip_force_and_slip", "tool_stiffness", "actuators_and_hoses",
                         "assembly_tolerances", "pin_restraint_and_extraction"],
                installation_verified=False, production_release=False)


def transfer_steps(models, access, tools, report, emit):
    """Publish one deterministic local illustration, never a ranked tool selection."""
    from hashlib import sha256
    from ..ir.assembly_resolve import translate
    from .bench_export import _roundtrip
    from .step_change import _difference
    from .step_pair import _mounted

    choices = report["screened_indices"]
    if not choices:
        return None
    index = max(choices, key=lambda i: (report["routes"][i]["from_y"], report["routes"][i]["side"], -i))
    path = report["routes"][index]
    tool, = [t for t in tools if t.name == path["tool"]]
    y, z = access["axis_yz_mm"]
    radius = access["diameter_mm"]/2
    side, approach = path["side"], path["from_y"]
    tail = path["end_x_mm"]
    stages = []
    for label, dx, grip, push in (
        ("staged", path["initial_dx_mm"], True, False),
        ("handoff", path["handoff_dx_mm"], True, True),
        ("opened", path["handoff_dx_mm"], True, True),
        ("seated", 0., False, True),
    ):
        bodies = dict(anchor=models["anchor"],
                      axle=_mounted(models["axle"], translate(dx, 0., 0.)[:3], copy=False))
        end = tail + dx
        ya, yb = sorted((y-approach*tool.pad_radius_mm, y+approach*tool.reach_mm))
        if grip:
            outer = end-side*tool.tail_setback_mm
            xa, xb = sorted((outer, outer-side*tool.jaw_width_mm))
            gap = radius+(tool.open_per_side_mm if label == "opened" else 0.)
            for sense, name in ((1, "upper"), (-1, "lower")):
                inside = z+sense*gap
                za, zb = sorted((inside, inside+sense*tool.jaw_thickness_mm))
                bodies[name] = _box(xa, xb, ya, yb, za, zb)
        if push:
            xa, xb = sorted((end, end+side*tool.blade_thickness_mm))
            bodies["blade"] = _box(xa, xb, ya, yb, z-tool.pad_radius_mm, z+tool.pad_radius_mm)
        saved, data = _roundtrip(bodies)
        if not all(_difference(shape, saved[key])["same_solid"] for key, shape in bodies.items()):
            raise ValueError("transfer geometry changed on STEP readback")
        for key in bodies.keys() - {"axle", "anchor"}:
            if _common(saved[key], saved["axle"]) or _common(saved[key], saved["anchor"]):
                raise ValueError("tool overlaps saved pin or anchor")
        file = "transfer-"+label+".step"
        emit(file, data)
        stages.append(dict(file=file, sha256=sha256(data).hexdigest(), readback=True,
                           bounds_mm={k: _bounds(v) for k, v in saved.items()}))
    return dict(route_index=index, stages=stages, local_only=True, production_release=False)

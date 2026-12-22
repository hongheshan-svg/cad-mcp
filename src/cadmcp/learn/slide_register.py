"""Register a shouldered frame and replay the floating block over a symmetric arc."""
import base64
import hashlib
import math
from itertools import combinations

from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from ..selection_order import screening_only
from ..slide_register import mount_window, pin_window
from ..traverse_trial import _walls
from .arc_handling import _member
from .arc_slot import _body
from .bench_export import _roundtrip
from .channel_export import _solid
from .pivot_bore import _band, inspect_pivot_bore
from .pivot_installation import _contact
from .port_body import _cut, _turned
from .register_tip import measure_tip
from .service_delta import verify_service_state
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_solids, _difference
from .step_pair import _bounds, _common, _mounted, _overlap, _read, _write_step
from .translation import _gap, check_translation

_EPS = 1e-5


def _move(shape, dx, dy):
    return _mounted(shape, translate(dx, dy, 0.)[:3], copy=False)


def _mount(q, parts, guard):
    frame, guide = parts["frame"], parts["guide"]
    plane = _bounds(guide)[0][2]
    a, b = _bounds(frame)
    if not a[2] < plane < b[2]:
        raise ValueError("frame must straddle the lower guide plane")
    crop = _box(a[0]-1, b[0]+1, a[1]-1, b[1]+1, plane, b[2]+1)
    volume, lip = _overlap(frame, crop)
    if not volume:
        raise ValueError("missing frame shoulder")
    edge = _bounds(guide)[1][1]-_bounds(lip)[0][1]
    threads, openings = _walls(guide, 2), _walls(frame, 2)
    sites = []
    for p in q.mount_centers_mm:
        holes = [w for w in openings if math.dist(p, w[:2]) < _EPS]
        pilots = [w for w in threads if math.dist(p, w[:2]) < _EPS and abs(w[3]-plane) < _EPS]
        if len(holes) != 2 or len(pilots) != 1:
            raise ValueError("expected a registered pilot and a stepped mounting bore")
        counter, bore = sorted(holes, key=lambda w: w[3])
        pilot = pilots[0]
        if (abs(counter[3]-a[2]) > _EPS or abs(counter[4]-bore[3]) > _EPS
                or abs(bore[4]-plane) > _EPS or not pilot[2] < q.shank_mm < bore[2] < q.head_mm < counter[2]):
            raise ValueError("inconsistent mount sections or fastener sizes")
        for obj, wall in ((guide, pilot), (frame, counter), (frame, bore)):
            _band(obj, wall[:2], wall[3:], [wall[2]/2]*2)
        sites.append(dict(center_mm=p, pilot_mm=pilot[2], pilot_depth_mm=pilot[4]-plane,
                          counterbore_mm=counter[2], bore_mm=bore[2], head_depth_mm=counter[4]-counter[3],
                          bearing_mm=(q.head_mm-bore[2])/2, head_gap_mm=(counter[2]-q.head_mm)/2,
                          shank_gap_mm=(bore[2]-q.shank_mm)/2))
    gap = min(min(s["shank_gap_mm"], s["head_gap_mm"], s["bearing_mm"]) for s in sites)
    window = mount_window(q, edge, gap, guard)
    result = dict(window=window, plane_z_mm=plane, original_intrusion_mm=edge, mounts=sites,
                  original_overlap_mm3=_common(frame, guide), issues=[])
    if not window["grid_count"]:
        return dict(result, issues=["no_mount_window"])
    shift = window["shift_y_mm"]
    moved = _move(frame, 0., shift)
    if _common(moved, guide) or _common(guide, moved):
        return dict(result, issues=["frame_collision"])
    for site in sites:
        xy = (*site["center_mm"], 0.)
        shoulder = a[2]+site["head_depth_mm"]
        for diameter, start, end in ((q.head_mm, a[2], shoulder), (q.shank_mm, shoulder, plane)):
            tool = _cylinder(xy, (0., 0., 1.), diameter/2+q.mount_error_mm+q.min_gap_mm, start, end)
            if _common(moved, tool):
                return dict(result, issues=["fastener_obstruction"])
    support = _contact(moved, guide, plane)
    if support["area_mm2"] < q.min_support_mm2:
        result["issues"].append("insufficient_support")
    return dict(result, support=support, revised_overlap_mm3=0.)


def _trim(pin, tip, diameter):
    from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain

    radius = diameter/2
    if not tip["chamfer_radial_mm"] < radius <= tip["diameter_mm"]/2:
        raise ValueError("tip stock or chamfer prevents trial")
    if abs(diameter-tip["diameter_mm"]) < 1e-8:
        return pin
    z, start, end = tip["end_z_mm"], tip["straight_start_z_mm"], tip["shoulder_z_mm"]
    axis = (*tip["center_mm"], 0.), (0., 0., 1.)
    outside = _cylinder(*axis, tip["diameter_mm"]/2+1, z-1, end)
    profile = _turned(*axis, [(z, radius-tip["chamfer_radial_mm"]), (start, radius), (end+1, radius)])
    revised = _cut(pin, _cut(outside, profile))
    merged = ShapeUpgrade_UnifySameDomain(revised, True, True, False)
    merged.Build()
    return _solid(merged.Shape())


def _replay(pin, tip, diameter, include):
    edited = _trim(pin, tip, diameter)
    data = _write_step(edited)
    actual = _read(data)
    measured = measure_tip(actual)
    delta = _difference(pin, actual)
    if (not _difference(edited, actual)["same_solid"] or delta["added"]["count"]
            or abs(measured["diameter_mm"]-diameter) > _EPS
            or not math.isclose(delta["removed"]["volume_mm3"], tip["volume_mm3"]-measured["volume_mm3"],
                                abs_tol=_EPS, rel_tol=1e-7)
            or any(abs(measured[k]-tip[k]) > _EPS for k in (
                "end_z_mm", "shoulder_z_mm", "shoulder_diameter_mm", "chamfer_axial_mm", "chamfer_radial_mm"))):
        raise ValueError("unintended change outside pin end")
    result = dict(readback=True, tip=measured, difference=delta, sha256=hashlib.sha256(data).hexdigest(),
                  coordinate_frame="as_registered_before_alignment")
    if include:
        result["step_base64"] = base64.b64encode(data).decode("ascii")
    return actual, result


def _travel(q, parts, tip, guard, parts_shift):
    x, y = tip["center_mm"]
    px, py = q.pivot_mm
    angle = math.radians(q.half_angle_deg)
    run = q.radius_mm*math.sin(angle)
    x0, x1 = px-x-run, px-x+run
    y0, y1 = py-y+q.radius_mm*math.cos(angle), py-y+q.radius_mm
    slide, block = parts["slide"], parts["block"]
    a, b = _bounds(block)
    low, high = _bounds(slide)
    gap = q.motion_gap_mm+guard
    # The block and slide share X. In slide coordinates only a straight
    # Y segment remains. The enclosing prism must be free over that segment.
    slot = _box(a[0], b[0], a[1]+y0, b[1]+y1, a[2], b[2])
    end_gap = min(a[1]+y0-low[1], high[1]-b[1]-y1)
    issues = []
    if end_gap <= gap or _common(slot, slide) or _common(slide, slot):
        issues.append("block_travel")
    # A gap above the floor would also pass the no-intersection test.
    # Prove a continuous layer of material below the whole swept footprint.
    # The thin probe witnesses contact only, never a load-bearing thickness.
    layer = max(.01, guard*5)
    support = _box(a[0], b[0], a[1]+y0, b[1]+y1, a[2]-layer, a[2])
    if _cut_solids(support, slide):
        issues.append("missing_slide_floor")
    floor = tip["end_z_mm"]-a[2]-q.axial_error_mm
    shoulder = tip["shoulder_z_mm"]-max(high[2], b[2])-q.axial_error_mm
    engagement = b[2]-max(a[2], tip["straight_start_z_mm"])-q.axial_error_mm
    if min(floor, shoulder) <= gap or engagement < q.min_straight_mm:
        issues.append("pin_axial_fit")
    d = tip["diameter_mm"]/2
    tip_path = _box(x-d, x+d, y+y0-d, y+y1+d, tip["end_z_mm"], tip["shoulder_z_mm"])
    if _gap(tip_path, slide) <= gap or _common(tip_path, slide):
        issues.append("pin_hits_slide")
    fixed = {k: parts[k] for k in ("guide", "frame")}
    travel = check_translation({"slide": slide}, fixed, [(x0, 0., 0.), (x1, 0., 0.)], gap, 2048)
    if travel["status"] != "clear":
        issues.append("slide:"+travel["status"])
    # The straight end stays inside the measured through bore. Above
    # the shoulder even a rotating non-round head fits its circumscribed box.
    pin_low, pin_high = _bounds(parts["pin"])
    radius = math.hypot(max(abs(v[0]-x) for v in (pin_low, pin_high)),
                        max(abs(v[1]-y) for v in (pin_low, pin_high)))
    sweeps = dict(block=_box(a[0]+x0, b[0]+x1, a[1]+y0, b[1]+y1, a[2], b[2]),
                  upper=_box(x+x0-radius, x+x1+radius, y+y0-radius, y+y1+radius,
                             tip["shoulder_z_mm"], pin_high[2]))
    sweeps["tip"] = _box(x+x0-d, x+x1+d, y+y0-d, y+y1+d, tip["end_z_mm"], tip["shoulder_z_mm"])
    clearances = {}
    for name, prism in sweeps.items():
        for k, obj in fixed.items():
            clearance = _gap(prism, obj)
            clearances[name+"/"+k] = clearance
            if clearance <= gap or _common(prism, obj):
                issues.append("envelope:"+name+"/"+k)
    return dict(issues=issues, slide_x_mm=[x0, x1], block_y_mm=[y0, y1], end_gap_mm=end_gap,
                floor_probe_mm=layer, block_relative_y_mm=[y0-parts_shift, y1-parts_shift],
                axial_end_lower_mm=floor, shoulder_lower_mm=shoulder, straight_lower_mm=engagement,
                slide=travel, envelope_gaps_mm=clearances)


def _state(parts, q, tip, angle, *, _capture=None):
    x, y = tip["center_mm"]
    px, py = q.pivot_mm
    u = px-q.radius_mm*math.sin(math.radians(angle))
    v = py+q.radius_mm*math.cos(math.radians(angle))
    pose = matmul(translate(u, v, 0.), matmul(rotate_xyz(0., 0., angle), translate(-x, -y, 0.)))
    trial = dict(parts, pin=_mounted(parts["pin"], pose[:3], copy=False))
    moves = {"slide": (u-x, 0., 0.), "block": (u-x, v-y, 0.)}
    moves = {k: delta for k, delta in moves.items() if math.hypot(*delta) > 1e-6}
    placed = {k: _move(obj, *moves[k][:2]) if k in moves else obj for k, obj in trial.items()}
    for left, right in combinations(placed, 2):
        if _common(placed[left], placed[right]):
            raise ValueError("interference at trial pose: "+left+"/"+right)
    _, data = _roundtrip(placed)
    result = verify_service_state(trial, data, removed=[], moved=moves)
    if _capture is not None:
        _capture[angle] = placed
    result.update(angle_deg=angle, axis_mm=[u, v], pin_transform=pose,
                  basis="post_mount_with_pin_rotated_before_slide_translation")
    if q.include_step:
        result["step_base64"] = base64.b64encode(data).decode("ascii")
    return result


@screening_only
def fit_slide_register(q, load, *, _capture=None):
    parts, sources = {}, {}
    for name in ("guide", "frame", "slide", "block", "pin"):
        ref = getattr(q, name)
        obj, count = _body(load(ref.part), "Z")
        parts[name] = _mounted(obj, ref.pose[:3], copy=False)
        sources[name] = dict(sha256=ref.part.sha256, ignored_shells=count, pose=ref.pose)
    guard = 2*max(_member(k, obj)[1]["tolerance_mm"] for k, obj in parts.items())
    tip = measure_tip(parts["pin"])
    block = parts["block"]
    bore = inspect_pivot_bore(block, tip["center_mm"], [p[2] for p in _bounds(block)])
    if (abs(bore["diameter_mm"]-q.bore_limits_mm[0]) > _EPS or bore["chamfers"]
            or bore["diameter_mm"] < tip["diameter_mm"]-_EPS):
        raise ValueError("expected lower-limit straight bore and no initial tip interference")
    mount = _mount(q, parts, guard)
    fits = pin_window(q, tip["diameter_mm"], guard)
    trial = fits["candidates"][q.trial_key]
    issues = mount["issues"]+trial["issues"]
    result = dict(status="hold", basis=q.basis, sources=sources, guard_mm=guard, tip=tip, bore=bore,
                  original_radial_mm=(bore["diameter_mm"]-tip["diameter_mm"])/2, mount=mount,
                  fit=fits, trial_key=q.trial_key, issues=issues, motion_authorized=False,
                  rework_authorized=False, assembly_release=False, scope="isolated_register",
                  pending=["actual_limits_and_loads", "slide_and_drive_play", "drive_and_stops",
                           "fastener_threads_and_retention", "mating_plate", "external_obstacles"])
    if issues:
        return result
    if trial["limits_mm"][0] <= 2*tip["chamfer_radial_mm"]:
        return dict(result, issues=["chamfer_consumes_tip"])
    shift = mount["window"]["shift_y_mm"]
    for k in ("frame", "slide"):
        parts[k] = _move(parts[k], 0., shift)
    parts["pin"], revision = _replay(parts["pin"], tip, trial["limits_mm"][1], q.include_step)
    travel = result["travel"] = _travel(q, parts, revision["tip"], guard, shift)
    if travel["issues"]:
        return dict(result, issues=travel["issues"])
    states = {k: _state(parts, q, revision["tip"], angle, _capture=_capture) for k, angle in (
        ("negative", -q.half_angle_deg), ("zero", 0.), ("positive", q.half_angle_deg))}
    return dict(result, trial_pin=revision, states=states)

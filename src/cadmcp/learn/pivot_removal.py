"""Verify full screw envelopes after the entire registered lower carriage withdraws."""
import base64
import math

from ..ir.assembly_resolve import translate
from ..pivot_removal import screen_travel
from ..selection_order import screening_only
from ..traverse_trial import _walls
from .bench_export import ChangedVolume, _roundtrip
from .pivot_bore import _band
from .pivot_joint import design_pivot_joint
from .pivot_trial import _turn
from .service_delta import verify_service_state
from .step_access import _cylinder
from .step_pair import _bounds, _common, _mounted
from .translation import _box_gap, _gap


def _column(xy, d, a, b):
    return _cylinder((*xy, 0.), (0., 0., 1.), d/2, a, b)


def _move(shape, offset):
    return _mounted(shape, translate(*offset)[:3], copy=False)


def _check_site(q, key, site, lower, margin):
    xy = site["center_mm"]
    bottom, top = q.joint.span_mm
    seat = top-site["depth_mm"]
    tip = seat-q.length_mm
    receiver = "Fixed/"+q.receivers[key]
    thread = lower[receiver]
    issues = []
    walls = [w for w in _walls(thread, 2) if math.dist(w[:2], xy) < 1e-5
             and abs(w[2]-q.pilot_mm) < 1e-5 and w[3] < bottom]
    if len(walls) != 1:
        return dict(issues=["missing_or_ambiguous_pilot"])
    x, y, d, lo, hi = walls[0]
    _band(thread, (x, y), (lo, hi), [d/2]*2)
    if (abs(_bounds(thread)[1][2]-bottom) > 1e-5 or hi > bottom+1e-5
            or tip-q.axial_error_mm <= lo or tip+q.axial_error_mm >= hi
            or _common(thread, _column(xy, q.pilot_mm, lo, bottom))):
        issues.append("pilot_depth_or_entry")
    gap = min((site["bore_mm"]-q.shank_mm)/2,
              (site["counterbore_mm"]-max(site["tool_diameter_mm"], q.head_mm))/2)-q.radial_error_mm
    if gap <= q.joint.min_radial_clearance_mm:
        issues.append("radial_clearance")
    if q.head_mm <= site["bore_mm"]+2*q.radial_error_mm:
        issues.append("head_support")
    recess = site["depth_mm"]-q.head_height_mm-q.axial_error_mm
    if recess < 0:
        issues.append("head_projection")
    if q.extension_mm-site["depth_mm"]-q.axial_error_mm <= margin:
        issues.append("barrel_reach")
    if issues:
        return dict(issues=issues, pilot_span_mm=[lo, hi], radial_gap_mm=gap, recess_mm=recess)
    rise = (math.floor((top-tip+margin+q.axial_error_mm+1e-6)/q.grid_mm)+1)*q.grid_mm
    end = seat+rise+q.head_height_mm+q.axial_error_mm
    tool = max(site["tool_diameter_mm"], q.head_mm)+2*q.radial_error_mm
    shank = q.shank_mm+2*q.radial_error_mm
    # The receiver is the only permitted nominal overlap, below the base.
    # The shank emerges through the original measured pilot and base bore.
    base = lower["Fixed/Base"]
    if (_common(base, _column(xy, shank, tip, end))
            or _common(base, _column(xy, tool, seat, end))):
        issues.append("base_obstruction")
    probes = [_column(xy, shank, tip-q.axial_error_mm, tip+rise+q.axial_error_mm),
              _column(xy, tool, seat, end),
              _column(xy, q.barrel_mm+2*q.radial_error_mm, seat+q.extension_mm-q.axial_error_mm,
                      max(end, seat+q.extension_mm)+1)]
    for name, obj in lower.items():
        if name not in ("Fixed/Base", receiver) and any(_gap(p, obj) <= margin for p in probes):
            issues.append("external:"+name)
    return dict(issues=issues, center_mm=xy, pilot_span_mm=[lo, hi], receiver=receiver,
                nominal_thread_overlap_mm3=_common(thread, _column(xy, q.shank_mm, tip, bottom)),
                radial_gap_mm=gap, recess_mm=recess, seat_z_mm=seat, tip_z_mm=tip,
                rise_mm=rise, tail_above_base_lower_mm=tip+rise-top-q.axial_error_mm)


def _external(q, lower, tools, row, margin):
    """Conservative stationary keep-outs along both legs and the final vertical draw."""
    down = (0., 0., -q.drop_mm)
    offset = row["offset_mm"]
    radius = max(q.barrel_mm, q.head_mm)/2+q.radial_error_mm
    boxes = {name: _bounds(obj) for name, obj in lower.items()}
    for name, tool in tools.items():
        x, y = tool["center_mm"]
        z = q.joint.span_mm[1]-tool["depth_mm"]-q.length_mm-q.axial_error_mm
        boxes["Gauge/"+name] = ((x-radius, y-radius, z), (x+radius, y+radius, q.joint.span_mm[1]))
    row["obstacles"] = {}
    for name, obstacle in q.obstacles_mm.items():
        limits = [(_box_gap(box, obstacle, a, b), key, phase)
                  for key, box in boxes.items()
                  for phase, a, b in (("down", (0.,)*3, down), ("transfer", down, offset))]
        for key, box in boxes.items():
            if key.startswith("Gauge/"):
                high = (*offset[:2], max(offset[2], obstacle[1][2]-box[0][2]))
                limits.append((_box_gap(box, obstacle, offset, high), key, "extraction"))
        gap, member, phase = min(limits)
        row["obstacles"][name] = dict(gap_lower_mm=gap, member=member, phase=phase)
        if gap <= margin:
            row["issues"].append("unresolved_keepout:"+name)


def _state(before, moved, plate, include):
    placed = {key: _move(shape, moved[key]) if key in moved else shape for key, shape in before.items()}
    try:
        _, data = _roundtrip(placed)
    except ChangedVolume:
        _, data = _roundtrip(placed, preserve_first=plate)
    check = verify_service_state(before, data, removed=[], moved=moved)
    if include:
        check["step_base64"] = base64.b64encode(data).decode("ascii")
    return check


@screening_only
def plan_pivot_removal(q, load):
    joint = q.joint.model_copy(deep=True)
    joint.installation.include_step = False
    before = {}
    original, _ = design_pivot_joint(joint, load, _capture=before)
    report = dict(status="hold", basis=q.basis, issues=[], motion_authorized=False, assembly_release=False,
                  scope="relative_lower_withdrawal_and_axial_envelopes", thread_verified=False,
                  pending=["isolation_and_support", "external_connections_and_guides", "pin_release_and_tolerances",
                           "actual_fasteners_and_threads", "tool_engagement_and_retention", "clear_working_space"],
                  recorded_screw=original.get("recorded_screw"), trial_key=original["trial_key"])
    ins = original.get("installation", {})
    if "preassembled:top" not in ins.get("geometric_routes", []):
        return dict(report, issues=["vertical_separation_not_verified"])
    report.update(source_sha256=joint.source.sha256, plate=ins["plate"], neighbors=ins["neighbors"],
                  initial_access=ins["base_tools"], vertical=ins["routes"]["preassembled:top"])
    lower = {k: v for k, v in before.items() if k.startswith("Fixed/")}
    top = joint.span_mm[1]
    margin = joint.installation.clearance_mm+ins["tolerance_guard_mm"]
    projection = original["candidates"][original["trial_key"]]["projection_mm"][1]
    tallest = max(_bounds(o)[1][2] for o in lower.values())
    if tallest > top+1e-5:
        return dict(report, issues=["lower_fixture_above_plane"])
    x, y, u, v = q.overhead_xy_mm
    for key in ("Plate", "Pivot", "Screw"):
        a, b = _bounds(before[key])
        if a[0] < x-1e-5 or a[1] < y-1e-5 or b[0] > u+1e-5 or b[1] > v+1e-5:
            report["issues"].append("overhead_bounds:"+key)
        projection = max(projection, top-a[2])
    if q.projection_mm < projection-1e-5:
        report["issues"].append("projection_understated")
    # After separation every lower member remains below the overhead slab
    # along the entire side leg. The vertical leg uses the registered pivot fit.
    gap = top-q.projection_mm-q.axial_error_mm-(tallest-q.drop_mm)
    report.update(transfer_gap_lower_mm=gap, clearance_required_mm=margin)
    if gap <= max(margin, joint.lift_clearance_mm):
        report["issues"].append("insufficient_drop")
    tools = ins["base_tools"]
    for k, t in tools.items():
        if any(k != j and math.dist(t["center_mm"], other["center_mm"]) <= (
                max(q.barrel_mm, q.head_mm)+2*q.radial_error_mm+margin) for j, other in tools.items()):
            report["issues"].append("adjacent_envelope:"+k)
    report["travel"] = options = screen_travel(q, tools, margin)
    for option in options.values():
        _external(q, lower, tools, option, margin)
    valid = [side for side, row in options.items() if not row["issues"]]
    if not valid:
        report["issues"].append("no_side_travel")
    sites = report["sites"] = {k: _check_site(q, k, t, lower, margin) for k, t in tools.items()}
    report["issues"].extend(k+":"+issue for k, row in sites.items() for issue in row["issues"])
    if report["issues"]:
        return report
    side = min(valid, key=lambda key: (options[key]["travel_mm"], key))
    shift = tuple(options[side]["offset_mm"])
    moved = {k: shift for k in lower}
    for key, site in sites.items():
        x, y = site["center_mm"]
        seat, tip = site["seat_z_mm"], site["tip_z_mm"]
        stem, head = q.shank_mm/2, q.head_mm/2
        gauge = _turn([(tip, stem), (seat, stem), (seat, head), (seat+q.head_height_mm, head)])
        name = "Gauge/"+key
        before[name] = _move(gauge, (x, y, 0.))
        moved[name] = (*shift[:2], shift[2]+site["rise_mm"])
    plate = load(joint.installation.plate.part)
    report.update(trial_side=side, lower_path_mm=[(0., 0., 0.), (0., 0., -q.drop_mm), shift],
                  initial=_state(before, {}, plate, q.include_step),
                  extracted=_state(before, moved, plate, q.include_step))
    return report

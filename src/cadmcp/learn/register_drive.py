"""Registered two-ear adjustment screw, nominal overlap and axial endplay trial."""
import base64
import math
from itertools import combinations

from ..feed_index import _scene
from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from ..selection_order import screening_only
from ..register_drive import screen_axial_play, screw_offsets, shim_job
from ..traverse_trial import _walls
from .arc_slot import _body
from .assembly_snapshot import match_snapshot
from .bench_export import _roundtrip
from .drive_overlap import inspect_drive_overlap
from .pivot_bore import _band
from .port_body import _cut
from .slide_register import fit_slide_register
from .step_access import _cylinder
from .step_change import _cut_solids
from .step_pair import _bounds, _common, _mounted, _volume

_EPS = 1e-5


def _cyl(axis, diameter, a, b):
    return _cylinder((0., *axis), (1., 0., 0.), diameter/2, a, b)


def _ring(axis, inner, outer, a, b):
    return _cut(_cyl(axis, outer, a, b), _cyl(axis, inner, a-1., b+1.))


def _bands(body, axis, *, inside):
    rows = sorted([w for w in _walls(body, 0, inner=inside)
                   if math.dist(w[:2], axis) <= _EPS], key=lambda w: w[3])
    # Y,Z,X cyclic permutation retains the handedness and the seam directions.
    part = _mounted(body, [[0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 0]], copy=False)
    for y, z, d, a, b in rows:
        _band(part if inside else part.Reversed(), [y, z], [a, b], [d/2]*2)
    return rows


def _span(part):
    return tuple(row[0] for row in _bounds(part))


def _measure(q, models, rod, nut):
    work, tail = q.drive, q.retention
    frame, slide = models["frame"], models["slide"]
    cores = [w for w in _walls(rod, 0, inner=False) if abs(w[2]-work.major_mm) < _EPS]
    if len(cores) != 1:
        raise ValueError("expected one major drive cylinder")
    axis = cores[0][:2]
    head, journal, tip = _bands(rod, axis, inside=False)
    left, right = _bands(frame, axis, inside=True)
    follower, = _bands(slide, axis, inside=True)
    if (not head[2] > journal[2] > tip[2] or not left[4] < right[3]
            or any(abs(x-y) > _EPS for x, y in (
                (head[4], journal[3]), (journal[4], tip[3]), (tip[2], tail.major_mm),
                (follower[2], work.pilot_mm), (follower[3], _span(slide)[0]), (follower[4], _span(slide)[1]),
                (journal[3], left[3]), (left[3], _span(frame)[0]), (right[4], _span(frame)[1]),
                (tip[3], _span(nut)[0]))) or min(left[2], right[2]) < journal[2]-_EPS):
        raise ValueError("drive shaft, follower or abutment mismatch")
    if any(limits[0] < a-_EPS or limits[1] > b+_EPS for limits, a, b in (
            (work.span_mm, journal[3], journal[4]), (tail.span_mm, tip[3], tip[4]))):
        raise ValueError("usable thread must remain on the straight shaft")
    if min(_span(nut)[1], _span(rod)[1]) < tail.span_mm[1]-_EPS:
        raise ValueError("retaining interval extends beyond the assembly")
    # Slotted nuts can interrupt the pilot near the end. Require intact
    # annular stock only over the explicitly registered useful interval.
    intact = _ring(axis, tail.pilot_mm, tail.major_mm, *tail.span_mm)
    if (_cut_solids(intact, nut) or _common(nut, _cyl(axis, tail.pilot_mm, *_span(nut)))):
        raise ValueError("retaining pilot blocked or interrupted inside useful span")
    if _common(rod, frame) or _common(frame, nut):
        raise ValueError("interference at shaft support")
    width = right[4]-left[3]
    bare = journal[4]-right[4]
    if bare <= 0:
        raise ValueError("no bare room for a thrust ring")
    return dict(axis_mm=axis, frame_span_mm=[left[3], right[4]], frame_width_mm=width,
                shoulder_span_mm=journal[3:], bare_float_mm=bare, support_bore_mm=[left[2], right[2]],
                support_radial_mm=(min(left[2], right[2])-journal[2])/2,
                follower_span_mm=follower[3:], head_mm=head[2], tail_straight_mm=tip[3:],
                nut_span_mm=_span(nut), ears_inner_mm=[left[4], right[3]])


def _coverage(q, measured, travel, axial_limit):
    # Relative slide-to-screw displacement is affine in both translations.
    # Its extrema lie at opposite ends of the two closed intervals.
    a, b = measured["follower_span_mm"]
    lo, hi = q.drive.span_mm
    offsets = [travel[0], travel[1]+axial_limit]
    spans = [[a+dx, b+dx] for dx in offsets]
    keep = min(max(0., min(y, hi)-max(x, lo)) for x, y in spans)
    tail = q.retention
    return dict(relative_spans_mm=spans, drive_usable_lower_mm=keep-q.drive.lost_mm,
                nut_usable_lower_mm=tail.span_mm[1]-tail.span_mm[0]-tail.lost_mm,
                full_travel_inside_span=spans[0][0] >= lo and spans[1][1] <= hi)


def _contact_rings(q, m, models, rod, nut):
    axis = m["axis_mm"]
    left, right = m["frame_span_mm"]
    stop = m["shoulder_span_mm"][1]
    inner = q.shim_id_mm-2*q.radial_allowance_mm
    outer = q.shim_od_mm+2*q.radial_allowance_mm
    if inner <= max(m["support_bore_mm"]) or outer > m["head_mm"]:
        return False
    frame = models["frame"]
    # Only a face witness. No inference of compressive strength or wear life.
    for body, x in ((frame, left), (frame, right-.01), (nut, stop), (rod, left-.01)):
        if _cut_solids(_ring(axis, inner, outer, x, x+.01), body):
            return False
    return True


def _overlaps(q, axis, rod, nut, slide):
    def check(obj, t):
        return inspect_drive_overlap(rod, obj, axis_mm=axis, outer_mm=t.major_mm,
                                     pilot_mm=t.pilot_mm, span_mm=_span(obj))
    return dict(slide=check(slide, q.drive), nut=check(nut, q.retention))


def _state(q, m, parts, rod, nut, shim, axial):
    dx = _span(parts["slide"])[0]-m["follower_span_mm"][0]
    motion = screw_offsets(q.drive, dx, axial)
    y, z = m["axis_mm"]
    pose = matmul(translate(axial, y, z), matmul(rotate_xyz(motion["phase_deg"], 0., 0.), translate(0., -y, -z)))
    def rotate(obj):
        return _mounted(obj, pose[:3], copy=False)
    group = dict(parts, rod=rotate(rod), nut=rotate(nut), shim=shim)
    overlap = _overlaps(q, m["axis_mm"], group["rod"], group["nut"], group["slide"])
    if not all(row["within_zone"] for row in overlap.values()):
        raise ValueError("drive intersection outside threaded envelope")
    for a, b in combinations(group, 2):
        if {a, b} & {"rod", "nut", "shim"} and {a, b} not in ({"slide", "rod"}, {"rod", "nut"}):
            if _common(group[a], group[b]):
                raise ValueError(f"unexpected drive interference: {a}/{b}")
    _, data = _roundtrip(group)
    proof = match_snapshot(data, group)
    result = dict(motion=motion, overlaps=overlap, readback=proof["passed"], sha256=proof["sha256"],
                  bounds_mm={k: row["bounds_mm"] for k, row in proof["matches"].items()},
                  solid_count=proof["count"], pose=pose)
    if q.include_step:
        result["step_base64"] = base64.b64encode(data).decode("ascii")
    return result


@screening_only
def check_register_drive(q, load):
    captured = {}
    local = q.mechanism.model_copy(update={"include_step": False})
    reg = fit_slide_register(local, load, _capture=captured)
    result = dict(status="hold", basis=q.basis, motion_authorized=False, thread_verified=False,
                  assembly_release=False, rework_authorized=False, issues=[], register=reg,
                  scope="registered_poses_only",
                  pending=["thread_pitch_hand_starts", "journal_running_fit", "nut_locking_and_thrust",
                           "axial_measurement", "wear_and_strength", "surrounding_clearance", "continuous_rotation"])
    if reg["issues"]:
        return dict(result, issues=["register_withheld"])
    shift = reg["mount"]["window"]["shift_y_mm"]
    models = captured[0.]

    def mount(ref):
        shape, count = _body(load(ref.part), "Z")
        pose = matmul(translate(0., shift, 0.), ref.pose)
        return _mounted(shape, pose[:3], copy=False), dict(sha256=ref.part.sha256, ignored_shells=count, pose=pose)

    rod, source_rod = mount(q.rod)
    nut, source_nut = mount(q.nut)
    m = _measure(q, models, rod, nut)
    overlap = _overlaps(q, m["axis_mm"], rod, nut, models["slide"])
    budget = screen_axial_play(q, reg["fit"], m["frame_width_mm"], m["bare_float_mm"])
    result.update(measurements=m, rod=source_rod, nut=source_nut, baseline_overlap=overlap, budget=budget)
    if not all(row["within_zone"] for row in overlap.values()):
        result["issues"].append("outside_thread_envelope")
    if m["support_radial_mm"] <= reg["guard_mm"]:
        result["pending"].append("zero_nominal_journal_clearance")
    if not _contact_rings(q, m, models, rod, nut):
        result["issues"].append("insufficient_thrust_land")
    choice = budget["trial"]
    if not choice:
        result["issues"].append("no_shim_for_registered_gap")
    if result["issues"]:
        return result
    travel = sorted(_span(parts["slide"])[0]-m["follower_span_mm"][0]
                    for angle, parts in captured.items() if angle != 0.)
    usable = result["coverage"] = _coverage(q, m, travel, choice["float_limits_mm"][1])
    if (not usable["full_travel_inside_span"] or usable["drive_usable_lower_mm"] < q.drive.minimum_mm
            or usable["nut_usable_lower_mm"] < q.retention.minimum_mm):
        return dict(result, issues=["insufficient_thread_coverage"])
    length = choice["thickness_mm"]
    x = m["frame_span_mm"][1]
    shim = _ring(m["axis_mm"], q.shim_id_mm, q.shim_od_mm, x, x+length)
    piece = _scene({"shim": shim})
    if not q.include_step:
        piece.pop("step_base64")
    expected = math.pi*(q.shim_od_mm**2-q.shim_id_mm**2)*length/4
    job = shim_job(q, length)
    job["local_to_world"] = [[0., 0., 1., x], [1., 0., 0., m["axis_mm"][0]],
                             [0., 1., 0., m["axis_mm"][1]], [0., 0., 0., 1.]]
    if not all(math.isclose(expected, v, abs_tol=1e-6) for v in (_volume(shim), job["volume_mm3"])):
        raise ValueError("wrong shim volume")
    if not job["checks"]["passed"]:
        return dict(result, issues=["shim_rules"], checks=job["checks"])
    if job["checks"]["warnings"]:
        result["pending"].append("shim_rule_warnings")
    end = length-m["bare_float_mm"]
    cases = [("negative", -local.half_angle_deg, 0.), ("zero", 0., 0.),
             ("opposite_stop", 0., end), ("positive", local.half_angle_deg, 0.)]
    states = {name: _state(q, m, captured[angle], rod, nut, shim, dx) for name, angle, dx in cases}
    return dict(result, shim=piece, states=states, job=job)

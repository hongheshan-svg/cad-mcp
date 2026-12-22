"""Registered access from the slotted end or over two opposed flats."""
import math

from ..face_drive import gauge_job
from ..feed_index import _scene
from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from ..locknut_access import _blank, _pose
from ..selection_order import screening_only
from ..traverse_trial import _walls
from .arc_slot import _body
from .body_motion import _match
from .face_drive_slot import measure_face_slot
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_solids
from .step_leaf import _measure
from .step_pair import _bounds, _common, _mounted, _volume
from .translation import _distance

_EPS = 1e-5


def _obstacles(q, load):
    solids = []
    _measure(len(q.bounds_mm), load(q.source), _capture=solids, max_count=32)
    indices = _match(solids, [lo+hi for lo, hi in q.bounds_mm.values()])
    models = {name: solids[i] for name, i in zip(q.bounds_mm, indices, strict=True)}
    extra = {}
    for key, ref in q.surrounding.items():
        body, ignored = _body(load(ref.part), "Z")
        models[key] = _mounted(body, ref.pose[:3], copy=False)
        extra[key] = dict(sha256=ref.part.sha256, ignored_shells=ignored, pose=ref.pose)
    return models, extra


def _inspect(shape, models, required):
    checks = {}
    for key, solid in models.items():
        gap, volume = _distance(shape, solid, (0., 0., 0.))
        checks[key] = dict(gap_mm=gap, common_mm3=volume)
    hits = [key for key, item in checks.items() if item["gap_mm"] < required+_EPS or item["common_mm3"]]
    return dict(checks=checks, blocked=hits, clear=not hits)


def _place(obj, pose):
    return _mounted(obj, pose[:3], copy=False)


def _axial(q, models, slot, opening):
    end, angle = slot["end_x_mm"], slot["angle_deg"]
    pose = matmul(translate(end-q.nose_mm, *q.axis_mm),
                  matmul(rotate_xyz(angle, 0., 0.), translate(0., 0., -q.thickness_mm/2)))
    if opening:
        shape = _blank(q, opening, q.pull_mm)
    else:
        shape = _box(0, q.length_mm+q.pull_mm, -q.width_mm/2, q.width_mm/2, 0, q.thickness_mm)
    sweep = _inspect(_place(shape, pose), models, q.required_gap_mm)
    ri, ro = slot["usable_radius_mm"]
    land = max(0., min(ro, q.width_mm/2)-max(ri, opening/2, q.shaft_mm/2))
    issues = []
    if land < q.required_land_mm:
        issues.append("short_flank")
    if not sweep["clear"]:
        issues.append("insertion")
    return dict(opening_mm=opening, land_mm=land, sweep=sweep, issues=issues, pose=pose)


def _side(q, slot, models):
    """Verify both lands independently and the entire pull along either slot direction."""
    size = q.side
    x = slot["end_x_mm"]-size.offset_mm
    world = matmul(translate(x, *q.axis_mm), rotate_xyz(slot["angle_deg"], 0., 0.))
    b, h, z = size.bearing_mm/2, size.thickness_mm/2, size.across_mm/2
    # An intact inner skin with no material just outside the same rectangle.
    for sign in [-1, 1]:
        def layer(a, d):
            return _place(_box(-h, h, -b, b, *sorted([sign*a, sign*d])), world)
        if (_cut_solids(layer(z-.001, z), models["nut"])
                or _common(layer(z, z+.001), models["nut"])):
            return dict(issues=["unconfirmed_flats"], paths=[])
    paths = []
    for phase in (0., 180.):
        angle = slot["angle_deg"]+phase
        pose = _pose(size, (x, *q.axis_mm), angle)
        sweep = _inspect(_place(_blank(size, size.opening_mm, q.pull_mm), pose), models, q.required_gap_mm)
        probes = []
        if sweep["clear"]:
            # Collision witnesses only. A clear sample cannot certify the arc.
            obstacles = {k: v for k, v in models.items() if k != "nut"}
            for turn in (-90., -45., 45., 90.):
                target = _pose(size, (x, *q.axis_mm), angle+turn)
                check = _inspect(_place(_blank(size, size.opening_mm), target), obstacles, q.required_gap_mm)
                probes.append(dict(turn_deg=turn, check=check))
        paths.append(dict(angle_deg=angle, pose=pose, sweep=sweep, probes=probes))
    return dict(paths=paths, issues=[] if any(p["sweep"]["clear"] for p in paths) else ["no_side_path"],
                turn_verified=False, basis=size.basis)


def _export(models, include, preserve=None):
    item = _scene(models, preserve_first=preserve)
    if not include:
        item.pop("step_base64")
    return item


@screening_only
def review_face_drive(q, load):
    models, extra = _obstacles(q, load)
    slot = measure_face_slot(models["nut"], q.axis_mm, q.pilot_mm)
    end = slot["end_x_mm"]
    rod = models["rod"]
    journal = [w for w in _walls(rod, 0, inner=False)
               if math.dist(w[:2], q.axis_mm) < _EPS and abs(w[2]-q.shaft_mm) < _EPS
               and w[3] < slot["floor_x_mm"] < w[4]]
    if len(journal) != 1 or _bounds(rod)[1][0] < slot["floor_x_mm"]:
        raise ValueError("missing registered shaft at the slot")
    flat = _axial(q, models, slot, 0.)
    options = [_axial(q, models, slot, opening) for opening in sorted(q.openings_mm)]
    trial = next(t for t in options if t["opening_mm"] == q.trial_mm)
    issues = list(trial["issues"])
    # Side coordinate of the outer corner after a small phase error.
    # Compare against a straight full-depth flank, not merely the mouth.
    corner = math.hypot(q.width_mm, q.thickness_mm)
    alpha = math.atan2(q.thickness_mm, q.width_mm)
    def phase_limit(gap):
        return math.degrees(math.asin(max(-1., min(1., (slot["width_mm"]-2*gap)/corner)))-alpha)
    phase = dict(contact_deg=phase_limit(0.), clearance_deg=phase_limit(q.required_gap_mm),
                 error_deg=q.phase_error_deg, full_flank=corner/2 <= slot["usable_radius_mm"][1])
    if not phase["full_flank"] or q.phase_error_deg >= phase["clearance_deg"]-1e-7:
        issues.append("slot_alignment")
    # Bound any angular position in the fixed surroundings. Co-rotation of
    # the nut is assumed, and shaft clearance is tested separately above.
    def cylinder(radius, low, high):
        return _cylinder((0., *q.axis_mm), (1., 0., 0.), radius, low, high)
    external = {k: s for k, s in models.items() if k not in ("nut", "rod")}
    radius = math.hypot(q.width_mm, q.thickness_mm)/2
    start = end-q.nose_mm
    stop = start+q.length_mm
    tip = _inspect(cylinder(radius, start, stop+q.pull_mm), external, q.required_gap_mm)
    holder = _inspect(cylinder(q.holder_diameter_mm/2, stop, stop+q.holder_length_mm+q.pull_mm),
                      models, q.required_gap_mm)
    if not tip["clear"]:
        issues.append("rotation_envelope")
    if not holder["clear"]:
        issues.append("holder_path")
    result = dict(status="hold", basis=q.basis, source_sha256=q.source.sha256, surrounding=extra,
                  slot=slot, shaft_end_mm=_bounds(rod)[1][0], shaft_straight_mm=journal[0][3:],
                  flat=flat, options=options, phase=phase, tip_envelope=tip, holder=holder, issues=issues,
                  side=_side(q, slot, models) if q.side else None,
                  motion_authorized=False, tool_authorized=False, assembly_release=False,
                  pending=["tool_strength", "grip_and_counterhold", "thread_motion", "actual_tool_and_cost",
                           "fit_tolerances", "full_machine_clearance"])
    if issues:
        return result
    job = gauge_job(q, trial["pose"])
    shape = _place(_blank(q, q.trial_mm), trial["pose"])
    if not math.isclose(job["volume_mm3"], _volume(shape), rel_tol=1e-7, abs_tol=1e-6):
        raise ValueError("gauge volume mismatch")
    if not job["checks"]["passed"]:
        return dict(result, issues=["gauge_rules"], checks=job["checks"])
    if "gauge" in models:
        raise ValueError("reserved gauge identity")
    preserve = None
    if q.preserve:
        preserve = load(q.surrounding[q.preserve].part)
        models = {q.preserve: models[q.preserve], **models}
    return dict(result, job=job, gauge=_export({"gauge": shape}, q.include_step),
                installed=_export(dict(models, gauge=shape), q.include_step, preserve))

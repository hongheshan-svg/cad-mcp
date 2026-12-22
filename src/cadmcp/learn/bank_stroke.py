"""Measure retracted cylinders, check full external travel and trial a flush fixed stop."""
import base64
import hashlib
import math
from itertools import combinations

from ..cylinder_trial import match_bodies, recognize, signature
from ..ir.assembly_resolve import translate
from ..jaw_contact import _patch
from ..jaw_pickup import _planes
from .bench_export import _match, _roundtrip
from .port_bank import _read
from .step_pair import _bounds, _mounted
from .translation import _box_gap, _distance, check_translation

EPS = 1e-5
ZERO = (0., 0., 0.)


def _offset(axis, mm):
    return tuple(mm*x for x in axis)


def _move(shape, delta):
    return _mounted(shape, translate(*delta)[:3], copy=False)


def _register(q, bodies, cylinder):
    group = recognize(q.cylinder, cylinder)
    names = list(bodies)
    boxes = [sum(_bounds(s), ()) for s in bodies.values()]
    used, drives = set(), []
    for d in q.drives:
        pose = d.pose_mm
        installed = [_mounted(s, pose[:3]) for s in cylinder]
        matches = []
        for shape in installed:
            box = sum(_bounds(shape), ())
            candidates = [name for name, b in zip(names, boxes) if math.dist(box, b) < .001]
            if len(candidates) != 1 or candidates[0] in used:
                raise ValueError("cannot uniquely bind every installed cylinder body")
            matches.extend(candidates)
            used.update(candidates)
        match_bodies(installed, [signature(bodies[k]) for k in matches])
        direction = tuple(group["sign"]*r[group["axis"]] for r in pose[:3])
        if drives and min(math.dist(direction, _offset(drives[0]["axis"], sign)) for sign in (1, -1)) > 1e-9:
            raise ValueError("full independent sweep requires parallel axes")
        drives.append(dict(occurrence=d.occurrence, axis=direction, rod=matches[group["rod"]],
                           nut=matches[group["nut"]], housing=matches[group["housing"]],
                           followers=d.followers, reference_mm=d.reference_mm,
                           working_range_mm=[d.reference_mm, d.reference_mm+d.work_mm] if d.work_mm else None,
                           extension_reserve_mm=q.cylinder.stroke_mm-d.reference_mm-d.work_mm if d.work_mm else None))
    if used.intersection(k for d in q.drives for k in d.followers):
        raise ValueError("cylinder members cannot be declared as followers")
    if (seating := getattr(q, "seating", None)) and used.intersection((seating.member, seating.support)):
        raise ValueError("cannot reseat a cylinder member")
    return group, drives


def _moving(d):
    return [*d["followers"], d["nut"], d["rod"]] + ([d["joint"]] if "joint" in d else [])


def _layout(bodies, drives, extension):
    placed = bodies.copy()
    for d in drives:
        for name in _moving(d):
            start = d["reference_mm"] if name in d["followers"] else 0.
            placed[name] = _move(bodies[name], _offset(d["axis"], extension-start))
    return placed


def _span(d, member, distance):
    # Starting on one shoulder, the follower can lag by up to the entire
    # backlash. Include free movement at each end even without a driving load.
    play = d.get("play_mm", 0.) if member in d["followers"] else 0.
    return (-play, distance) if distance > 0 else (distance, play)


def _sweep(bodies, drives, distance, gap, budget, *, include_pair=None):
    """Starting at a common endpoint, reduce independent parallel strokes to relative motion."""
    boxes = {k: _bounds(s) for k, s in bodies.items()}
    owners = {k: i for i, d in enumerate(drives) for k in _moving(d)}
    fixed = bodies.keys()-owners.keys()
    checks, samples = [], 0
    counts = dict(box=0, measured=0, fixed_relative=0)
    limiting = None

    def pairs():
        for k, i in owners.items():
            for other in sorted(fixed):
                d = drives[i]
                if k == d["rod"] and other == d["housing"]:
                    continue
                # The running interface has its own continuous profile and end checks.
                if k == d.get("block") and other == d.get("rail"):
                    continue
                yield k, other, i, None
        for k, other in combinations(owners, 2):
            i, j = owners[k], owners[other]
            if i == j:
                d = drives[i]
                if {k, other} == {d["rod"], d["nut"]}:
                    continue
                # These three interfaces are measured in the local joint study.
                if "joint" in d and d["joint"] in (k, other) and (
                        {k, other}-{d["joint"]} <= {d["rod"], d["nut"], d["fork"]}):
                    continue
            yield k, other, i, j

    for k, other, i, j in pairs():
        if include_pair is not None and not include_pair(k, other):
            continue
        axis = drives[i]["axis"]
        lo, hi = _span(drives[i], k, distance)
        extra = 0.
        if i == j:
            # Followers may be bolted together. Never allow interpenetration.
            if k in drives[i]["followers"] and other in drives[i]["followers"]:
                counts["fixed_relative"] += 1
                if _box_gap(boxes[k], boxes[other], ZERO, ZERO) > EPS:
                    continue
                if samples >= budget:
                    return dict(status="unresolved", reason="budget", samples=samples)
                separation, overlap = _distance(bodies[k], bodies[other], ZERO)
                samples += 1
                if overlap:
                    return dict(status="blocked", reason="rigid_group_overlap", pair=[k, other],
                                overlap_mm3=overlap, samples=samples)
                continue
            # The follower and its own rod are correlated, even while reversing.
            play = drives[i].get("play_mm", 0.)
            relative = math.copysign(play, distance)*(-1 if k in drives[i]["followers"] else 1)
            lo, hi = sorted((0., relative))
        elif j is not None:
            # Subtract independent intervals on a common axis, allowing for axis error.
            other_axis = drives[j]["axis"]
            sign = 1 if math.sumprod(axis, other_axis) >= 0 else -1
            left, right = _span(drives[j], other, distance)
            extra = max(abs(left), abs(right))*math.dist(other_axis, _offset(axis, sign))
            lo -= max(sign*left, sign*right)
            hi -= min(sign*left, sign*right)
        a, b = _offset(axis, lo), _offset(axis, hi)
        if distance < 0:
            a, b = b, a
        box_gap = _box_gap(boxes[k], boxes[other], a, b)-extra-EPS
        if box_gap > gap:
            counts["box"] += 1
            bound = box_gap
        else:
            if samples >= budget:
                return dict(status="unresolved", reason="budget", samples=samples, pair=[k, other])
            row = check_translation({k: bodies[k]}, {other: bodies[other]}, [a, b],
                                    gap+extra+EPS, budget-samples)
            samples += row["distance_checks"]
            counts["measured"] += 1
            checks.append(row)
            if row["status"] != "clear":
                return dict(status=row["status"], pair=[k, other], samples=samples, checks=checks,
                            relative_offsets=j is not None, witness=row["witness"])
            bound = row["limiting_bound"]["gap_lower_mm"]-extra
        if limiting is None or bound < limiting["lower_mm"]:
            limiting = dict(pair=[k, other], lower_mm=bound, method="box" if box_gap > gap else "interval")
    return dict(status="clear", samples=samples, counts=counts, limiting_bound=limiting, checks=checks)


def _holes(spec, member, support, axis, sign, plane):
    from ..traverse_trial import _walls

    def openings(shape, diameter, side):
        return [(x, y) for x, y, d, a, b in _walls(shape, axis)
                if abs(d-diameter) <= EPS and abs((b if side > 0 else a)-plane) <= EPS]

    holes = openings(member, spec.member_diameter_mm, sign)
    targets = openings(support, spec.support_diameter_mm, -sign)
    if len(holes) != spec.count:
        raise ValueError("unexpected seating hole count at the mating plane")
    rows, used = [], set()
    for center in sorted(holes):
        matches = [p for p in targets if math.dist(p, center) <= spec.max_offset_mm+EPS]
        if len(matches) != 1 or matches[0] in used:
            raise ValueError("expected unique aligned support openings at the mating plane")
        used.add(matches[0])
        rows.append(dict(center_mm=center, support_mm=matches[0], offset_mm=math.dist(center, matches[0])))
    return rows


def _seat(q, bodies, drives):
    """Only close opposed extreme planar faces. No sideways fitting or hole reinterpretation."""
    i = "XYZ".index(q.toward[1])
    sign = 1 if q.toward[0] == "+" else -1
    axis = [sign*float(j == i) for j in range(3)]
    part, support = bodies[q.member], bodies[q.support]
    forward = int(sign > 0)
    plane = _bounds(support)[1-forward][i]
    shift = sign*(plane-_bounds(part)[forward][i])
    if shift < -EPS or shift > q.max_shift_mm:
        raise ValueError("seating gap outside allowed adjustment")
    delta = _offset(axis, shift)
    moved = _move(part, delta)
    # Install the common plane at local Y=0 with the moving face pointing along +Y.
    x = [float(j == (i+2) % 3) for j in range(3)]
    z = [sign*float(j == (i+1) % 3) for j in range(3)]
    frame = [[*x, 0.], [*axis, -plane*sign], [*z, 0.]]
    faces = list(_planes(_mounted(moved, frame), 1, 0.))
    pads = list(_planes(_mounted(support, frame), -1, 0.))
    area = _patch(faces, pads)["area_mm2"]
    if area < q.min_area_mm2 or _distance(moved, support, ZERO)[1]:
        raise ValueError("insufficient planar contact at stop seating")
    followers = {k for d in drives for k in _moving(d)}
    for k, other in bodies.items():
        if k not in followers and k not in (q.member, q.support):
            if _box_gap(_bounds(moved), _bounds(other), ZERO, ZERO) <= EPS:
                if _distance(moved, other, ZERO)[0] <= EPS:
                    raise ValueError("seated member has unintended static contact")
    holes = _holes(q.holes, moved, support, i, sign, plane) if q.holes else []
    return {**bodies, q.member: moved}, dict(member=q.member, support=q.support, basis=q.basis,
                                            shift_mm=delta, contact_area_mm2=area, openings=holes,
                                            hole_centers_checked=bool(holes), fastening_verified=False)


def check_bank_stroke(q, trial, source):
    shapes = _read(len(q.bounds_mm), trial)
    indices = _match(shapes, [sum(box, ()) for box in q.bounds_mm.values()])
    bodies = {k: shapes[i] for k, i in zip(q.bounds_mm, indices, strict=True)}
    cylinder = _read(q.cylinder.body_count, source)
    recognition, drives = _register(q, bodies, cylinder)
    length = q.cylinder.stroke_mm
    gap = q.gap_mm+q.loss_mm
    reserve_issues = []
    for d, row in zip(q.drives, drives, strict=True):
        low = d.retract_reserve_mm or 0.
        high = length-d.work_mm-(d.extend_reserve_mm or 0.)
        row.update(retract_reserve_mm=d.reference_mm, required_retract_mm=d.retract_reserve_mm,
                   required_extend_mm=d.extend_reserve_mm, reference_window_mm=[low, high] if high >= low else None,
                   minimum_stroke_at_reference_mm=d.reference_mm+d.work_mm+(d.extend_reserve_mm or 0.))
        if d.reference_mm < low or d.reference_mm > high+1e-9:
            reserve_issues.append(dict(occurrence=d.occurrence, retract_shortfall_mm=max(0., low-d.reference_mm),
                                       extension_shortfall_mm=max(0., d.reference_mm-high)))
    result = dict(status="hold", basis=q.basis, recognition=recognition, drives=drives, input_sha256=q.sha256,
                  scope="declared_rigid_followers_and_external_nominal_strokes", required_mm=gap,
                  initial=None, trial=None, reserve_issues=reserve_issues, motion_authorized=False, production_release=False,
                  internal_fit_verified=False, follower_connection_verified=False, mounting_verified=False)
    if reserve_issues:
        return result
    start = _layout(bodies, drives, 0.)
    path = initial = _sweep(start, drives, length, gap, q.sample_limit)
    result["initial"] = initial
    if q.seating and initial["status"] == "blocked" and q.seating.member in initial.get("pair", ()):
        bodies, adjustment = _seat(q.seating, bodies, drives)
        path = _sweep(_layout(bodies, drives, 0.), drives, length, gap, q.sample_limit)
        result["trial"] = dict(adjustment=adjustment, sweep=path)
    if path["status"] == "clear" and q.export_step:
        end = _layout(bodies, drives, length)
        restored, data = _roundtrip(end)
        check = None
        if result["trial"]:
            _, check = _seat(q.seating, restored, drives)
            if math.hypot(*check["shift_mm"]) > EPS:
                raise ValueError("seating lost on STEP readback")
        reverse = _sweep(restored, drives, -length, gap, q.sample_limit)
        if reverse["status"] != "clear":
            raise ValueError("return travel unverified on STEP readback")
        result["extended"] = dict(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                                  bounds_mm={k: _bounds(s) for k, s in restored.items()}, reverse=reverse,
                                  seating_readback=check, position_mm=length, production_release=False)
    return result

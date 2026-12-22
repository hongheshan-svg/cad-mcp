"""Independent checks in the original STEP frame for proposed section details."""
import hashlib
import math

from ..detailing import check_drawing, plan_part_drawing
from ..ir.resolve import resolve_part
from ..section import section_scope
from .step_counterbores import counterbores_from_bytes


_EPS = 1e-5  # numerical comparison only, never a manufacturing tolerance


def _wall(shape, points):
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

    from .step_wall_distance import _segment

    a, b = points
    query = IntCurvesFace_ShapeIntersector()
    query.Load(shape, 1e-7)
    query.Perform(gp_Lin(gp_Pnt(*a), gp_Dir(0, 0, 1)), -_EPS, b[2] - a[2] + _EPS)
    if not query.IsDone() or query.NbPnt() != 2:
        return False
    ends = sorted((query.Pnt(i).Coord() for i in (1, 2)), key=lambda p: p[2])
    return (all(math.dist(x, y) <= _EPS for x, y in zip(ends, points))
            and _segment(shape, *points) == "inside_sample_no_crossing")


def _matches(site, hole, inst):
    if site["issues"] or site.get("termination") != "outer_plane" or site["face"] != hole.face:
        return False
    diameter, depth = hole.cbore
    expected = (diameter, depth, hole.drill)
    observed = (site["seat_diameter_mm"], site["seat_depth_mm"], site["bore_diameter_mm"])
    if not all(abs(a - b) <= _EPS for a, b in zip(expected, observed)):
        return False
    for key, length in (("entry_mm", 0), ("shoulder_mm", depth), ("exit_mm", hole.depth)):
        target = [x - n * length for x, n in zip(inst.xyz, inst.normal)]
        if math.dist(target, site[key]) > _EPS:
            return False
    return True


def _pointed_cut(sec, hole, inst):
    """Expected longitudinal profile, including both ends of the slot ridge."""
    if sec.kind not in {"full", "step"} or sec.view not in {"front", "left"}:
        return False
    axis = int(sec.view == "left")
    other = 1 - axis
    a, b, radius = hole.capsule(inst)
    lo, hi = sorted((a[axis], b[axis]))
    if not any(start <= lo - radius and end >= hi + radius
               and max(abs(c[other] - offset) for c in (a, b)) < 1e-7
               for start, end, offset in sec.path):
        return False

    def point(u, depth):
        xyz = list(inst.xyz)
        xyz[axis] = u
        xyz[2] -= depth * inst.normal[2]
        return xyz

    depth = hole.depth
    tip = depth + hole.drill_point_depth
    profile = [point(lo - radius, 0), point(lo - radius, depth), point(lo, tip)]
    if hole.slot:
        profile.append(point(hi, tip))
    profile.extend([point(hi + radius, depth), point(hi + radius, 0)])
    return any(len(line) == len(profile) and all(math.dist(x, y) < 1e-6 for x, y in zip(line, order))
               for line in sec.geometry.get("edges", ()) for order in (profile, profile[::-1]))


def _pointed_samples(shape, hole, inst):
    """Probe the straight wall, taper and end ridge from inside the nominal void."""
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

    query = IntCurvesFace_ShapeIntersector()
    query.Load(shape, 1e-7)
    samples = []

    def probe(origin, direction, expected):
        query.Perform(gp_Lin(gp_Pnt(*origin), gp_Dir(*direction)), 0, expected + 1.)
        hit = min((query.WParameter(i) for i in range(1, query.NbPnt()+1)), default=None) if query.IsDone() else None
        samples.append(dict(origin_mm=origin, direction=direction, expected_mm=expected, observed_mm=hit,
                            matched=hit is not None and abs(hit - expected) <= _EPS))

    x, y, z = inst.xyz
    sign = -inst.normal[2]
    a, b, r = hole.capsule(inst)
    half = math.dist(a, b) / 2
    ux, uy = ((b[0]-a[0])/(2*half), (b[1]-a[1])/(2*half)) if half else (1., 0.)
    depth, point = hole.depth, hole.drill_point_depth
    for d, radius in ((depth/2, r), (depth+point/2, r/2)):
        origin = (x, y, z + sign*d)
        for side in (-1, 1):
            probe(origin, (side*ux, side*uy, 0), radius + half)
            probe(origin, (-side*uy, side*ux, 0), radius)
    # The two ends alone would also match separate drilled holes.
    # Offset from the singular cone apex where a ray can miss a trimmed face.
    for offset in ((-half, 0., half) if half else (0.,)):
        for side in (-1, 1):
            shift = side * r / 8
            entry = (x+offset*ux-shift*uy, y+offset*uy+shift*ux, z-sign*.1)
            probe(entry, (0, 0, sign), .1+depth+point*7/8)
    return samples


def _aligned_sites(sites, frame):
    from ..ir.common import FACE_NORMAL
    from .shoulder_registration import _map

    if not sites:
        return None
    faces = {v: k for k, v in FACE_NORMAL.items()}
    mapped = []
    for site in sites["sites"]:
        normal = _map(frame, FACE_NORMAL[site["face"]], vector=True)
        points = {key: _map(frame, site[key]) for key in ("entry_mm", "shoulder_mm", "exit_mm")}
        mapped.append(dict(site, **points, face=faces[normal], axis=next(i for i, v in enumerate(normal) if v)))
    return dict(sites, sites=mapped)


def _matrix(frame):
    return [[sign if j == axis else 0 for j in range(3)] + [shift]
            for axis, sign, shift in zip(frame["axes"], frame["signs"], frame["shift_mm"], strict=True)]


def _hole_mapping(model, first, other):
    """Compare nominal group indices in two source-to-part poses, without assigning a datum."""
    from ..ir.assembly_resolve import apply, invert_rigid, matmul

    relative = matmul(other + [[0, 0, 0, 1]], invert_rigid(first))
    rotation = [row[:3] + [0] for row in relative[:3]]

    groups = []
    for hole in model.holes:
        mapping = []
        for inst in hole.instances:
            target = apply(relative, inst.xyz)
            normal = apply(rotation, inst.normal)
            hits = [s.index for s in hole.instances if tuple(s.normal) == normal and math.dist(s.xyz, target) <= _EPS]
            mapping.append(dict(start=inst.index, end=hits[0] if len(hits) == 1 else None))
        groups.append(dict(group=hole.name, centers=mapping))
    return groups


def _compare_solid(source, rebuilt):
    from .step_pair import _common, _volume

    original, trial = _volume(source), _volume(rebuilt)
    if min(original, trial) <= 0:
        raise ValueError("nonpositive STEP volume")
    common = _common(source, rebuilt)
    # Numerical screening only. No machining allowance is inferred from the volume.
    epsilon = max(1e-7, 1e-11*max(original, trial))
    if not math.isfinite(common) or common > min(original, trial) + epsilon:
        raise ValueError("inconsistent STEP intersection")
    return dict(source_mm3=original, rebuilt_mm3=trial, common_mm3=common,
                source_only_mm3=max(0., original-common), rebuilt_only_mm3=max(0., trial-common),
                numerical_epsilon_mm3=epsilon, matched=max(original, trial)-common <= epsilon)


def check_step_sections(data, part, drawing, frame_left_mm, *, register_axes=False, rebuilt_data=None):
    from .shoulder_registration import _frames
    from .step_pair import _bounds, _mounted, _read

    if part.name != drawing.model or not math.isfinite(frame_left_mm) or frame_left_mm < 0:
        raise ValueError("expected a matching part drawing and nonnegative frame margin")
    model = resolve_part(part)
    plan = plan_part_drawing(drawing, model, frame_left_mm=frame_left_mm)
    scope = section_scope(model, plan.sections)
    shape = _read(data)
    rebuilt = _read(rebuilt_data) if rebuilt_data is not None else None
    sites = counterbores_from_bytes(data) if any(h.cbore for h in model.holes) else None
    base = dict(step_sha256=hashlib.sha256(data).hexdigest(), scope=scope,
                findings=check_drawing(plan), production_release=False, native_verified=False)
    if sites:
        base["source_counterbore_issues"] = [
            dict(shoulder_face=s["shoulder_face"], source_entry_mm=s["entry_mm"], issues=s["issues"])
            for s in sites["sites"] if s["issues"]]
        base["unresolved_shoulders"] = sites["unresolved"]
    if rebuilt is not None:
        base["rebuilt_sha256"] = hashlib.sha256(rebuilt_data).hexdigest()
    if not register_axes:
        report = base | _evaluate(shape, sites, model, plan, scope, base["findings"])
        if rebuilt is not None:
            report["solid_comparison"] = _compare_solid(shape, rebuilt)
            if not report["solid_comparison"]["matched"]:
                report["issues"].append(dict(reason="solid_mismatch"))
                report["status"] = "hold"
        return report

    # Keep the original STEP face identifiers. Do not re-export the rotated solid.
    attempts, matches = [], []
    bounds = list(zip(*_bounds(shape)))
    box = model.bbox
    base.update(source_bounds_mm=bounds, part_bounds_mm=[(box.xmin, box.xmax), (box.ymin, box.ymax),
                                                        (box.zmin, box.zmax)])
    for frame in _frames(bounds, box):
        matrix = _matrix(frame)
        mounted = _mounted(shape, matrix)
        result = _evaluate(mounted, _aligned_sites(sites, frame),
                           model, plan, scope, base["findings"])
        attempt = dict(source_to_part_mm=matrix, issues=result["issues"])
        attempts.append(attempt)
        if not result["issues"] and rebuilt is not None:
            attempt["solid_comparison"] = result["solid_comparison"] = _compare_solid(mounted, rebuilt)
            if not result["solid_comparison"]["matched"]:
                result["issues"].append(dict(reason="solid_mismatch"))
        if not result["issues"]:
            matches.append((matrix, result))
    base.update(registration_trials=attempts, matching_frames=len(matches))
    if len(matches) == 1:
        matrix, result = matches[0]
        return dict(base, source_to_part_mm=matrix, **result)
    if matches:
        base["ambiguous_hole_centers"] = [
            dict(from_matrix=matches[0][0], to_matrix=matrix, groups=_hole_mapping(model, matches[0][0], matrix))
            for matrix, _ in matches[1:]]
    reason = "ambiguous_registration" if matches else "registration_mismatch" if attempts else "bounds_mismatch"
    return dict(base, status="hold", holes=[], pointed_holes=[], floors=[], issues=[dict(reason=reason)])


def _evaluate(shape, sites, model, plan, scope, findings):
    floors = []
    covered = {(row["group"], row["index"]) for cut in scope["cuts"] for row in cut["axial_counterbores"]}
    checks, issues, used = [], [], set()
    for hole in model.holes:
        if not hole.cbore:
            continue
        for inst in hole.instances:
            hits = [site for site in sites["sites"] if hole.through and not hole.intermediate_recesses
                    and not hole.slot and _matches(site, hole, inst)]
            face = hits[0]["shoulder_face"] if len(hits) == 1 else None
            matched = face is not None and face not in used
            if matched:
                used.add(face)
            else:
                issues.append(dict(reason="unmatched_counterbore", group=hole.name, index=inst.index))
            checks.append(dict(group=hole.name, index=inst.index, matched=matched, shoulder_face=face,
                               axial_section=(hole.name, inst.index) in covered))
    if sites and (len(used) != len(sites["sites"]) or sites["unresolved"] or sites["excluded_open_shells"]):
        issues.append(dict(reason="unaccounted_step_geometry"))
    if scope["counterbore_groups_without_axial_evidence"]:
        issues.append(dict(reason="missing_axial_section", groups=scope["counterbore_groups_without_axial_evidence"]))
    for cut in scope["cuts"]:
        for floor in cut["nominal_floor_segments"]:
            matched = _wall(shape, floor["points_mm"])
            floors.append(dict(**floor, section=cut["label"], matched=matched))
            if not matched:
                issues.append(dict(reason="floor_segment_mismatch", pocket=floor["pocket"]))
    pointed = []
    for hole in model.holes:
        if (hole.type not in {"simple", "slot"} or hole.through or not hole.drill_point_depth
                or hole.face not in {"top", "bottom"} or hole.intermediate_recesses):
            continue
        axial = False
        for inst in hole.instances:
            labels = [sec.label for sec in plan.sections if _pointed_cut(sec, hole, inst)]
            axial |= bool(labels)
            samples = _pointed_samples(shape, hole, inst)
            matched = all(row["matched"] for row in samples)
            pointed.append(dict(group=hole.name, index=inst.index, sections=labels,
                                matched=matched, samples=samples))
            if not matched:
                issues.append(dict(reason="pointed_profile_mismatch", group=hole.name, index=inst.index))
        if not axial:
            issues.append(dict(reason="missing_pointed_section", group=hole.name))
    if not floors and not covered and not pointed:
        issues.append(dict(reason="no_supported_section_witness"))
    if any(f["severity"] == "error" for f in findings):
        issues.append(dict(reason="drawing_error"))
    return dict(status="hold" if issues else "sample_match", holes=checks, floors=floors,
                pointed_holes=pointed, issues=issues)

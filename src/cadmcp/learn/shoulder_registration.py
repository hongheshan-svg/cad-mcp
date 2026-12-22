"""Compare STEP shoulders with nominal part features under proper axis rotations."""
from itertools import permutations, product
import math

from ..detailing import HOLE_FACE_VIEWS, reverse_rims
from ..ir.counterbore_channels import counterbore_channels

# Numerical alignment threshold in model mm. Never a manufacturing tolerance.
_EPS = .001


def _frames(bounds, box):
    target = [(box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax)]
    for axes in permutations(range(3)):
        if any(abs(bounds[j][1] - bounds[j][0] - (hi-lo)) > _EPS
               for j, (lo, hi) in zip(axes, target, strict=True)):
            continue
        parity = (-1)**sum(a > b for i, a in enumerate(axes) for b in axes[i+1:])
        for signs in product((-1, 1), repeat=3):
            if math.prod(signs) != parity:
                continue
            shift = [target[i][0] - sign*bounds[j][int(sign < 0)]
                     for i, (j, sign) in enumerate(zip(axes, signs, strict=True))]
            yield dict(axes=axes, signs=signs, shift_mm=shift)


def _map(frame, point, *, vector=False):
    return tuple(point[j]*sign + (0 if vector else frame["shift_mm"][i])
                 for i, (j, sign) in enumerate(zip(frame["axes"], frame["signs"], strict=True)))


def _matches(frame, candidate, hole, site):
    diameter, depth = hole.cbore
    if (abs(candidate["seat_diameter_mm"] - diameter) > _EPS
            or abs(candidate["bore_diameter_mm"] - hole.drill) > _EPS):
        return None
    expected = [x - n*depth for x, n in zip(site.xyz, site.normal, strict=True)]
    measured = _map(frame, candidate["shoulder_mm"])
    error = math.dist(expected, measured)
    if error > _EPS:
        return None
    for key, sign in (("entries_mm", 1), ("exits_mm", -1)):
        for point in candidate[key]:
            observed = _map(frame, point)
            length = math.dist(measured, observed)
            projected = [x + sign*n*length for x, n in zip(measured, site.normal, strict=True)]
            if math.dist(projected, observed) > _EPS or length <= 0:
                return None
    depths = candidate["observed_depths_mm"]
    return dict(shoulder_face=candidate["shoulder_face"], center_mm=measured, error_mm=error,
                bore_junction=candidate.get("bore_junction"),
                nominal_depth_mm=depth, observed_depths_mm=depths, observed_webs_mm=candidate["observed_webs_mm"],
                review_mouth=any(abs(d-depth) > _EPS for d in depths))


def _expected_rings(part):
    # Only explicit circular edge selections can change a nominal entrance.
    breaks = [(point, finish["size"]) for finish in part.finishes
              if finish["type"] == "chamfer" and finish.get("arc_count")
              for point in finish["edge_points"][-finish["arc_count"]:]]
    for hole in part.holes:
        if hole.cbore or hole.csink or hole.slot:
            continue
        for site in hole.instances:
            n = site.normal
            sizes = [size for p, size in breaks if abs(math.dist(p, site.xyz) - hole.drill/2) <= _EPS
                     and abs(sum((x-y)*a for x, y, a in zip(p, site.xyz, n, strict=True))) <= _EPS]
            if sizes:
                size, = sizes
                yield site.xyz, n, hole.drill + 2*size
                yield tuple(x-a*size for x, a in zip(site.xyz, n, strict=True)), n, hole.drill
            else:
                yield site.xyz, n, hole.drill


def _landmarks(frame, circles, landmarks):
    observed = [(_map(frame, c["center_mm"]), _map(frame, c["axis"], vector=True), c["diameter_mm"])
                for c in circles]
    used = set()
    for center, normal, diameter in landmarks:
        hits = [i for i, (point, axis, d) in enumerate(observed)
                if abs(d-diameter) <= _EPS and math.dist(point, center) <= _EPS
                and min(math.dist(axis, normal), math.dist(axis, [-n for n in normal])) <= 1e-7]
        if len(hits) != 1 or hits[0] in used:
            return False
        used.add(hits[0])
    return True


def register_shoulders(report, part):
    """Keep every consistent frame. Symmetry must not silently assign hole identities."""
    candidates = report["candidates"]
    sites = [(hole, inst) for hole in part.holes if hole.cbore for inst in hole.instances]
    landmarks = list(_expected_rings(part))
    result = dict(part=part.name, expected_count=len(sites), measured_count=len(candidates),
                  epsilon_mm=_EPS, production_release=False, sites=[], frames=[])
    if not sites or len(sites) != len(candidates):
        return dict(result, status="no_sites" if not sites and not candidates else "count_mismatch")
    evidence = report["frame"]
    frames = list(_frames(evidence["observed_bounds_mm"], part.bbox))
    if not frames:
        return dict(result, status="bounds_mismatch")
    fits = []
    for frame in frames:
        matches = []
        used = set()
        for hole, inst in sites:
            hits = [m for c in candidates if (m := _matches(frame, c, hole, inst))]
            if len(hits) != 1 or hits[0]["shoulder_face"] in used:
                break
            used.add(hits[0]["shoulder_face"])
            matches.append(hits[0])
        else:
            fits.append((frame, matches))
    if not fits:
        return dict(result, status="pattern_mismatch")
    result.update(pattern_frames=len(fits), landmark_count=len(landmarks))
    if landmarks:
        fits = [(frame, matches) for frame, matches in fits if _landmarks(frame, evidence["split_circles"], landmarks)]
        if not fits:
            return dict(result, status="landmarks_unconfirmed")
    for frame, matches in fits:
        result["frames"].append(dict(**frame, faces=[m["shoulder_face"] for m in matches]))
    exits = {(h.name, rim["instance"]): rim["center_mm"] for h in part.holes if h.cbore and h.through
             for rim in reverse_rims(part, h, HOLE_FACE_VIEWS[h.face][-1])}
    mouths = {}
    for row in counterbore_channels(part):
        mouths.setdefault((row["group"], row["instance"]), []).append(row)
    for i, (hole, inst) in enumerate(sites):
        alternatives = {matches[i]["shoulder_face"]: matches[i] for _, matches in fits}
        exit_point = exits.get((hole.name, inst.index))
        web = math.dist(inst.xyz, exit_point) - hole.cbore[1] if exit_point is not None else None
        confirmed = web is not None and web > 0 and all(
            abs(w-web) <= _EPS for m in alternatives.values() for w in m["observed_webs_mm"])
        cuts = mouths.get((hole.name, inst.index), [])
        # Multiple intersecting cuts need a combined contour measurement.
        levels = [hole.cbore[1]] if not cuts else (
            cuts[0]["wall_levels_mm"] if len(cuts) == 1 and not cuts[0]["reaches_seat"] else None)
        mouth_matches = bool(levels) and all(
            len(m["observed_depths_mm"]) == len(levels) and
            all(abs(a-b) <= _EPS for a, b in zip(sorted(m["observed_depths_mm"]), levels, strict=True))
            for m in alternatives.values())
        result["sites"].append(dict(group=hole.name, instance=inst.index, unique=len(alternatives) == 1,
                                    planned_mouth_levels_mm=levels, mouth_matches=mouth_matches,
                                    planned_web_mm=web, web_matches=confirmed,
                                    alternatives=list(alternatives.values())))
    return dict(result, status="unique" if len(fits) == 1 else "ambiguous")


def compare_part_file(report, path):
    import hashlib
    import yaml

    from ..ir import PartSpec
    from ..ir.resolve import resolve_part

    raw = path.read_bytes()
    try:
        first = next(yaml.safe_load_all(raw), None)
    except yaml.YAMLError as exc:
        raise ValueError("invalid YAML part specification") from exc
    spec = PartSpec.model_validate(first)
    return dict(register_shoulders(report, resolve_part(spec)), spec_sha256=hashlib.sha256(raw).hexdigest(),
                step_sha256=report["sha256"], part_no=spec.part_no)

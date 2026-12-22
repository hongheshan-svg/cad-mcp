"""Infer paired side contacts and split coaxial passages from measured cylinder walls."""
import math
from collections import Counter
from itertools import combinations

from .ir.assembly_resolve import apply
from .side_locator import EPS, SideLocator, _wall, advance, dot, review, sub


def _unit(v):
    length = math.hypot(*v)
    if not length > EPS:
        raise ValueError("degenerate direction")
    return tuple(x/length for x in v)


def _rotate(m, direction):
    return tuple(dot(row[:3], direction) for row in m[:3])


def _open_run(wall, pose):
    """A full cylindrical wall open at both ends. May be one step of a stepped hole."""
    a, b = wall["rims"]
    if a["disk"] or b["disk"]:
        return None
    p, q = a["center_mm"], b["center_mm"]
    length = math.dist(p, q)
    radius = a["radius_mm"]
    if (not length > EPS or not radius > EPS or abs(radius-b["radius_mm"]) > EPS
            or not math.isclose(wall["area_mm2"], 2*math.pi*radius*length, rel_tol=1e-6)):
        return None
    axis = _unit(sub(q, p))
    for rim, sign in ((a, -1), (b, 1)):
        if (math.dist(rim["normal"], [sign*v for v in axis]) > 1e-7
                or abs(abs(dot(rim["axis"], axis))-1) > 1e-8):
            return None
    return dict(ends=[apply(pose, c) for c in (p, q)], diameter_mm=2*radius)


def _split(a, b):
    if abs(a["diameter_mm"]-b["diameter_mm"]) > EPS:
        return None
    # Order by distance along the common axis, irrespective of native rim order.
    p, q = sorted(a["ends"])
    axis = _unit(sub(q, p))
    ends = [p, q, *b["ends"]]
    distances = [dot(sub(x, p), axis) for x in ends]
    if any(math.dist(advance(p, axis, d), x) > EPS for x, d in zip(ends, distances, strict=True)):
        return None
    if not (max(distances[2:]) < -EPS or min(distances[2:]) > distances[1]+EPS):
        return None
    ordered = [x for _, x in sorted(zip(distances, ends))]
    return dict(diameter_mm=a["diameter_mm"], stations_assembly_mm=ordered)


def plan(pair, walls):
    if len(walls) > 256:
        raise ValueError("more than 256 cylinder walls, split the base study")
    bores, runs = [], []
    for wall in walls:
        if run := _open_run(wall, pair.base.pose):
            runs.append(run)
        for a, b in (wall["rims"], reversed(wall["rims"])):
            if a["disk"] or not b["disk"]:
                continue
            axis = _unit(sub(a["center_mm"], b["center_mm"]))
            try:
                bore = _wall(a["center_mm"], axis, walls)
            except ValueError:
                continue
            bores.append((a["center_mm"], axis, bore["diameter_mm"]))
    splits = [s for a, b in combinations(runs, 2) if (s := _split(a, b))]
    m = pair.mate_from_base()
    trials = []
    for (p, axis, d), (q, second, other) in combinations(bores, 2):
        delta = sub(q, p)
        if (abs(d-other) > EPS or math.dist(axis, second) > 1e-8 or abs(dot(delta, axis)) > EPS
                or math.hypot(*delta) <= max(d, other)):
            continue
        # Two equal radii admit two external common tangent planes parallel to the axes.
        normal = _unit([axis[i-2]*delta[i-1]-axis[i-1]*delta[i-2] for i in range(3)])
        for sign in (1, -1):
            toward = tuple(sign*v for v in normal)
            trials.append(dict(mouths_mm=[p, q], outward=axis, toward=toward, diameter_mm=d,
                               mate_points=[apply(m, c) for c in (p, q)],
                               axis_mate=_rotate(m, axis), toward_mate=_rotate(m, toward)))
    if len(trials) > 256 or len(splits) > 256:
        raise ValueError("too many possible pairs, narrow the study before native measurement")
    return dict(trials=trials, splits=splits, flat_bottom_count=len(bores), open_run_count=len(runs))


def screen(trial, nearest, bounds):
    axis, toward = trial["axis_mate"], trial["toward_mate"]
    points = trial["mate_points"]
    if any(abs(nearest-dot(p, toward)-trial["diameter_mm"]/2) > EPS for p in points):
        return dict(excluded="not_at_outer_plane")
    far = -min(bounds(tuple(-x for x in axis)))
    extent = max(far-dot(p, axis) for p in points)
    if extent <= EPS:
        return dict(excluded="behind_mouth")
    return dict(extent_mm=extent)


def _passages(pair, splits, mate_walls):
    runs = [run for wall in mate_walls if (run := _open_run(wall, pair.mate.pose))]
    for split in splits:
        stations = split["stations_assembly_mm"]
        matches = []
        for run in runs:
            if abs(run["diameter_mm"]-split["diameter_mm"]) > EPS:
                continue
            a, b = run["ends"]
            if any(math.dist(x, stations[1]) <= EPS and math.dist(y, stations[2]) <= EPS
                   for x, y in ((a, b), (b, a))):
                matches.append(run)
        if len(matches) == 1:
            yield dict(**split, wall_lengths_mm=[math.dist(a, b) for a, b in zip(stations, stations[1:])],
                       total_span_mm=math.dist(stations[0], stations[-1]), kind="three_coaxial_walls")


def summarize(pair, walls, study, evidence):
    found, rejected = [], Counter()
    for trial, support in zip(study["trials"], evidence["supports"], strict=True):
        if "excluded" in support:
            rejected[support["excluded"]] += 1
            continue
        request = SideLocator(base=pair.base, mate=pair.mate, basis="equal-bore probe to neighbor axial extent",
                              projection_mm=support["extent_mm"], trial_diameter_mm=trial["diameter_mm"],
                              mouths_mm=trial["mouths_mm"], outward=trial["outward"], toward=trial["toward"])
        a, b = review(request, walls, support)["sites"]
        if any(s["status"] != "nominal_tangency" for s in (a, b)):
            rejected["missing_tangent_face"] += 1
            continue
        common = [[max(i, u), min(j, v)] for i, j in a["projected_spans_mm"]
                  for u, v in b["projected_spans_mm"] if min(j, v)-max(i, u) > EPS]
        if not common:
            rejected["no_shared_axial_range"] += 1
            continue
        found.append(dict(kind="paired_side_tangency", sites=[a, b], shared_projected_spans_mm=common,
                          measurement_request=request.model_dump(mode="json")))
    passages = list(_passages(pair, study["splits"], evidence["mate_walls"]))
    return dict(ok=True, status="candidates_for_review" if found or passages else "no_candidate_in_scope",
                base_flat_bottom_bores=study["flat_bottom_count"], base_open_wall_segments=study["open_run_count"],
                side_directions_tested=len(study["trials"]), excluded_side_directions=dict(rejected),
                split_pairs_tested=len(study["splits"]), mate_solid_count=evidence["body_count"],
                side_candidates=found, passage_candidates=passages, purpose_confirmed=False, fit_verified=False,
                full_assembly_checked=False, purchase_authorized=False, production_release=False)

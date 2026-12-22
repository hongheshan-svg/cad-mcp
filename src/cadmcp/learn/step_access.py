"""Straight outward sweeps of coaxial installation envelopes on registered STEP solids."""
import math

from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.StdFail import StdFail_NotDone
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from .step_axial_stock import _local_frame
from .step_pair import _bounds, _common, _mounted, _overlap, _travel_box
from .step_scene import EPS, _enclosing_box, _near


def _cylinder(point, direction, radius, start, end):
    base = [x+start*n for x, n in zip(point, direction)]
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*base), gp_Dir(*direction)), radius, end-start).Shape()


def _check(probe, solid, contact_probe, frame, start, length, stroke):
    try:
        common, overlap = _overlap(probe, solid)
        if common > 0:
            low, high = _bounds(_mounted(overlap, frame))
            if not (math.isfinite(low[2]) and math.isfinite(high[2])
                    and start-EPS <= low[2] <= high[2] <= start+length+stroke+EPS):
                return dict(status="blocked", common_mm3=common, timing="unresolved")
            # The moving section at displacement t covers [start+t, start+length+t].
            # Only the first encounter is inferred; disjoint hits may have gaps.
            first = min(stroke, max(0., low[2]-start-length))
            return dict(status="blocked", common_mm3=common, axial_bounds_mm=[low[2], high[2]],
                        first_contact_mm=first, timing="at_start" if first <= EPS else "during_stroke")
        query = BRepExtrema_DistShapeShape(contact_probe, solid)
        if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
            return dict(status="unresolved")
        if query.Value() <= EPS:
            return dict(status="contact", point_mm=query.PointOnShape2(1).Coord())
        return None
    except (ValueError, StdFail_NotDone):
        return dict(status="unresolved")


def check_access(shapes, bounds, sites, requests, failed, *, head_stroke=None):
    results = []
    for req in requests:
        site = sites[req.site]
        direction = [-n for n in site.inward]
        origin = [x+site.web_mm*n for x, n in zip(site.entry_mm, direction)]
        row = dict(site=req.site, name=req.name, plate=site.plate, origin_mm=origin, outward=direction,
                   stroke_mm=req.stroke_mm, radial_allowance_mm=req.radial_allowance_mm, basis=req.basis,
                   status="unverified_site", sections=[], production_release=False)
        results.append(row)
        if req.site in failed:
            continue
        frame = _local_frame(gp_Ax2(gp_Pnt(*origin), gp_Dir(*direction)))
        start = 0.
        row["status"] = "clear"
        blockers = set()
        for section in req.sections:
            stroke = head_stroke if start == 0 and head_stroke is not None else req.stroke_mm
            end = start + section.length_mm + stroke
            radius = section.diameter_mm/2 + req.radial_allowance_mm
            probe = _cylinder(origin, direction, radius, start, end)
            box = _enclosing_box(probe)
            hits = []
            for key, other in bounds.items():
                if not _near(box, other):
                    continue
                # Keep the entire volume test. Exempt only the seating plane of the
                # registered plate from the zero-distance test for the first band.
                contact = probe
                if start == 0 and key == site.plate:
                    contact = _cylinder(origin, direction, radius, 4*EPS, end)
                hit = _check(probe, shapes[key], contact, frame, start, section.length_mm, stroke)
                if hit:
                    blockers.add(key)
                    hits.append(dict(part=key, **hit))
                    if hit["status"] == "blocked":
                        row["status"] = "blocked"
                    elif row["status"] != "blocked":
                        row["status"] = "review"
            row["sections"].append(dict(name=section.name, start_mm=start, initial_end_mm=start+section.length_mm, end_mm=end,
                                        swept_diameter_mm=2*radius, hits=hits))
            start += section.length_mm
        row["joint_obstructions"] = sorted(blockers & {site.plate, site.tap})
        row["neighbor_obstructions"] = sorted(blockers - {site.plate, site.tap})
    return results


def late_install_candidates(sites, results):
    """Removing one neighbor subtracts only its hits from each fixed sweep."""
    groups = {}
    for row in results:
        groups.setdefault(row["name"], {})[row["site"]] = row
    candidates = []
    for name, rows in groups.items():
        if set(rows) != set(range(len(sites))):
            continue
        blocked = [r for r in rows.values() if r["status"] != "clear"]
        if not blocked or any(r["status"] != "blocked" or r["joint_obstructions"] for r in blocked):
            continue
        blockers = {h["part"] for r in blocked for s in r["sections"] for h in s["hits"]}
        if len(blockers) != 1:
            continue
        part, = blockers
        last = [i for i, site in enumerate(sites) if part in (site.tap, site.plate)]
        if not last or any(rows[i]["status"] != "clear" for i in last):
            continue
        candidates.append(dict(name=name, install_last=part, first_sites=sorted(set(rows) - set(last)),
                               last_sites=last, restored_sites=sorted(r["site"] for r in blocked),
                               scope="fixed_sweeps_only", insertion_path_verified=False, production_release=False))
    return candidates


def _installed_probes(scene, candidate):
    """Use declared first-section heads and full thread-depth cylindrical envelopes."""
    threads = {t.site: t for t in scene.thread_envelopes}
    probes = {p.site: p for p in scene.access_sweeps if p.name == candidate["name"]}
    for i in candidate["first_sites"]:
        site, probe, thread = scene.sites[i], probes[i], threads[i]
        head = probe.sections[0]
        outward = [-x for x in site.inward]
        for name, diameter, start, end in (
            ("head", head.diameter_mm, site.web_mm, site.web_mm + head.length_mm),
            ("shank", thread.major_mm, -thread.depth_mm, site.web_mm),
        ):
            yield (i, name), _cylinder(site.entry_mm, outward, diameter/2 + probe.radial_allowance_mm, start, end)


def _route_samples(moving, solid, axis, sign, offset):
    """Sample the middle of the axial overlap window and the seated position."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_SHELL
    from .locator_walls import _items
    from .pad_support import _area, _boolean

    def projection(shape):
        return sorted(sign * corner[axis] for corner in _bounds(shape))

    a, b = projection(moving)
    c, d = projection(solid)
    lo, hi = max(0., c-b), min(abs(offset[axis]), d-a)
    samples = []
    for distance in ([(lo+hi)/2] if hi-lo > EPS else []) + [0.]:
        shift = [0., 0., 0.]
        shift[axis] = sign * distance
        matrix = [[float(i == j) for j in range(3)] + [shift[i]] for i in range(3)]
        placed = _mounted(moving, matrix, copy=False)
        common = _common(placed, solid)
        sample = dict(offset_mm=shift, common_mm3=common)
        if not common and distance <= hi + EPS and distance >= lo - EPS:
            sample["coincident_area_mm2"] = sum(
                _area(_boolean(BRepAlgoAPI_Common(x, y)))
                for x in _items(placed, TopAbs_SHELL, "Shell") for y in _items(solid, TopAbs_SHELL, "Shell"))
        samples.append(sample)
    return samples


def _box_route(moving, fixed, axis, sign, gap):
    """A clear conservative box proves nominal separation. Box hits alone never prove a collision."""
    low, high = _bounds(moving)
    edge = max(sign * b[1 if sign > 0 else 0][axis] for _, _, b in fixed)
    near = sign * (low if sign > 0 else high)[axis]
    offset = [0., 0., 0.]
    offset[axis] = sign * max(gap, edge - near + gap)
    sweep, start, end = _travel_box(moving, offset)
    hits, nearest, fastener = [], None, None
    for key, solid, box in fixed:
        distances = [max(0., a - b, c - d) for a, b, c, d in zip(start, box[1], box[0], end)]
        bound = nearest if isinstance(key, str) else fastener
        if bound is not None and math.hypot(*distances) > max(EPS, bound["gap_mm"]):
            continue
        tag = dict(part=key) if isinstance(key, str) else dict(site=key[0], section=key[1])
        try:
            query = BRepExtrema_DistShapeShape(sweep, solid)
            if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
                raise ValueError("unresolved separation")
            distance = query.Value()
            if distance <= EPS:
                volume = _common(sweep, solid)
                samples = _route_samples(moving, solid, axis, sign, offset)
                state = "box_overlap" if volume > 0 else "contact_review"
                if any(s["common_mm3"] > 0 for s in samples):
                    state = "collision"
                hits.append(dict(**tag, status=state, common_mm3=volume, samples=samples))
            else:
                if nearest is None or distance < nearest["gap_mm"]:
                    nearest = dict(**tag, gap_mm=distance)
                if not isinstance(key, str) and (fastener is None or distance < fastener["gap_mm"]):
                    fastener = dict(**tag, gap_mm=distance)
        except (ValueError, StdFail_NotDone):
            hits.append(dict(**tag, status="unresolved"))
    status = next((s for s in ("collision", "unresolved", "box_overlap", "contact_review")
                   if any(h["status"] == s for h in hits)), "clear")
    simultaneous = {}
    for hit in hits:
        for sample in hit.get("samples", []):
            if sample.get("coincident_area_mm2", 0) > 0 and "part" in hit:
                simultaneous.setdefault(tuple(sample["offset_mm"]), []).append(hit["part"])
    contacts = [dict(offset_mm=point, parts=parts) for point, parts in simultaneous.items() if len(parts) > 1]
    return dict(start_side=("+" if sign > 0 else "-") + "XYZ"[axis], start_offset_mm=offset,
                simultaneous_contacts=contacts,
                swept_box_mm=[start, end], status=status, hits=hits, nearest_positive=nearest, nearest_positive_fastener=fastener)


def _paired_supports(shapes, scene, moving, req):
    from ..spacer_fit import spacer_fit

    axis = "XYZ".index(req.axis)
    keys = (req.reference, moving)
    digests = [p.sha256 for p in scene.parts if p.id in keys]
    if len(digests) != 2 or digests[0] != digests[1]:
        raise ValueError("expected distinct instances of one spacer STEP")
    supports, intervals = [], []
    for key in keys:
        low, high = _bounds(shapes[key])
        if abs(high[axis] - low[axis] - req.nominal_mm) > EPS:
            raise ValueError("spacer span does not match declared nominal")
        faces = [set(), set()]
        for site in scene.sites:
            if site.tap != key or abs(abs(site.inward[axis]) - 1) > 1e-9:
                continue
            side = int(site.inward[axis] < 0)
            if abs(site.entry_mm[axis] - (low, high)[side][axis]) <= EPS:
                faces[side].add(site.plate)
        if any(len(face) != 1 for face in faces) or faces[0] == faces[1]:
            raise ValueError("missing or ambiguous opposed support sites")
        supports.append([next(iter(face)) for face in faces])
        intervals.append([low[axis], high[axis]])
    if supports[0] != supports[1] or math.dist(*intervals) > EPS:
        raise ValueError("spacers do not share support planes")
    return dict(supports=supports[0], nominal_planes_mm=intervals[0], **spacer_fit(req))


def late_install_paths(shapes, bounds, scene, candidates):
    req = scene.late_install_probe
    report = dict(scope="straight_box_and_declared_fastener_envelopes", production_release=False,
                  request=req.model_dump(), routes=[], insertion_path_verified=False)
    candidate = next((c for c in candidates if c["name"] == req.sweep and c["install_last"] == req.part), None)
    if not candidate:
        return dict(report, status="no_matching_candidate")
    if req.spacer_fit:
        report["spacer_fit"] = _paired_supports(shapes, scene, req.part, req.spacer_fit)
    fixed = [(key, shapes[key], box) for key, box in bounds.items() if key != req.part]
    for key, solid in _installed_probes(scene, candidate):
        fixed.append((key, solid, _enclosing_box(solid)))
    routes = [_box_route(shapes[req.part], fixed, axis, sign, req.start_gap_mm)
              for axis in range(3) for sign in (1, -1)]
    return dict(report, status="review", routes=routes, first_fasteners=len(candidate["first_sites"]))


def _proximity(probe, solid, key, *, test_volume=False):
    try:
        if test_volume:
            volume = _common(probe, solid)
            if volume:
                return dict(part=key, status="blocked", common_mm3=volume)
        query = BRepExtrema_DistShapeShape(probe, solid)
        if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
            return dict(part=key, status="unresolved")
        if query.Value() <= EPS:
            return dict(part=key, status="contact")
    except (ValueError, StdFail_NotDone):
        return dict(part=key, status="unresolved")
    return None


def withdrawal_access(shapes, bounds, scene, before, failed, travel):
    """Recheck fixed joints with the moving instance still present at its endpoint."""
    from collections import ChainMap

    moving = scene.moving
    shift = scene.withdrawal_mm

    def translated(fraction):
        matrix = [[float(i == j) for j in range(3)] + [v*fraction] for i, v in enumerate(shift)]
        return _mounted(shapes[moving], matrix)

    placed = translated(1.)
    shifted = ChainMap({moving: placed}, shapes)
    boxes = {**bounds, moving: _enclosing_box(placed)}
    release = [i for i, s in enumerate(scene.sites) if moving in (s.plate, s.tap)]
    fixed = [req for req in scene.access_sweeps if req.site not in release]
    after = check_access(shifted, boxes, scene.sites, fixed, failed)
    original = {(row["site"], row["name"]): row["status"] for row in before}
    for row in after:
        row["before_status"] = original[row["site"], row["name"]]

    # Keep scenarios separate even when another gauge clears the same site.
    groups = []
    for name in sorted({r.name for r in fixed}):
        def status(i):
            return original.get((i, name), "missing")

        rows = [r for r in after if r["name"] == name]
        groups.append(dict(name=name, release_checks=[dict(site=i, status=status(i)) for i in release],
                           missing_or_unclear=[i for i in release if status(i) != "clear"],
                           cleared=[r["site"] for r in rows if r["before_status"] == "blocked"
                                    and r["status"] == "clear"],
                           lost_access=[r["site"] for r in rows if r["before_status"] == "clear"
                                        and r["status"] != "clear"]))

    # The travel box is conservative. Even zero-volume contact merits a fit review.
    envelope, _, _ = _travel_box(shapes[moving], shift)
    route = _enclosing_box(envelope)
    near, endpoint = [], []
    for key, volume in travel.items():
        if not volume and _near(route, bounds[key]):
            hit = _proximity(envelope, shapes[key], key)
            if hit:
                near.append(hit)
        if _near(boxes[moving], bounds[key]):
            hit = _proximity(placed, shapes[key], key, test_volume=True)
            if hit:
                endpoint.append(hit)
    suspects = sorted(k for k, v in travel.items() if v)
    samples = []
    if suspects:
        for fraction in (.25, .5, .75):
            sample = translated(fraction)
            box = _enclosing_box(sample)
            hits = []
            for key in suspects:
                if _near(box, bounds[key]):
                    hit = _proximity(sample, shapes[key], key, test_volume=True)
                    if hit:
                        hits.append(hit)
            samples.append(dict(fraction=fraction, hits=hits))
    return dict(moving=moving, withdrawal_mm=shift, release_sites=release, groups=groups,
                travel_box_overlaps=suspects, intermediate_samples=samples,
                travel_box_contacts=near, endpoint_hits=endpoint, endpoint_results=after,
                removal_path_verified=False, production_release=False)


def search_withdrawals(shapes, bounds, scene, before, failed):
    from ..withdrawal_search import classify_shift, propose_shifts, review_order
    from .step_scene import _route_intersections

    req = scene.withdrawal_search
    moving = scene.moving
    selected = [r for r in before if r["name"] == req.name]
    fixed = [r for r in selected if moving not in (scene.sites[r["site"]].plate, scene.sites[r["site"]].tap)]
    targets = [r for r in fixed if moving in r.get("neighbor_obstructions", [])]
    missing = sorted(set(range(len(scene.sites))) - {r["site"] for r in selected})
    report = dict(request=req.model_dump(mode="json"), moving=moving, missing_sites=missing,
                  target_sites=[r["site"] for r in targets], options=[], review_order=[],
                  removal_path_verified=False, production_release=False)
    if missing or failed or len(fixed) == len(selected):
        return dict(report, status="incomplete_schedule")
    if not targets:
        return dict(report, status="no_obstruction")
    probes = [r for r in scene.access_sweeps if r.name == req.name]
    for option in propose_shifts(req, _bounds(shapes[moving]), targets):
        report["options"].append(option)
        if option["distance_mm"] > option["limit_mm"]:
            option["status"] = "outside_limit"
            continue
        vector = tuple(option["withdrawal_mm"])
        trial = scene.model_copy(update={"withdrawal_mm": vector, "access_sweeps": probes})
        travel, _, _ = _route_intersections(shapes, bounds, moving, vector)
        check = withdrawal_access(shapes, bounds, trial, selected, failed, travel)
        option["status"] = classify_shift(check)
        # Keep exceptions and counts instead of repeating all clear sections per direction.
        rows = check.pop("endpoint_results")
        option["check"] = dict(check, endpoint_count=len(rows),
                               endpoint_issues=[row for row in rows if row["status"] != "clear"])
    report["review_order"] = review_order(report["options"])
    return dict(report, status="review" if report["review_order"] else "no_candidate")

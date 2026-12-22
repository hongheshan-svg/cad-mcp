"""Compare declared mounting sites with resolved feature spans, without native face data."""
from collections import defaultdict
import hashlib
import json
import math
from itertools import product

from .ir.assembly import MountingSite

from .ir.assembly_resolve import apply, invert_rigid, matmul
from .ir.common import FACE_NORMAL
from .ir.opposed_seats import opposed_seats
from .ir.profile_clearance import plate_clearances
from .ir.resolve import face_point
from .ir.side_drills import side_drill_clearances


def _rectangle(profile):
    if profile.shape == "rect":
        return not profile.data.get("corner_radius")
    x0, x1, y0, y1 = profile.bbox2d
    return (profile.shape == "polygon" and len(profile.outline) == 4
            and set(profile.outline) == set(product((x0, x1), (y0, y1)))
            and all(a[0] == b[0] or a[1] == b[1] for a, b in zip(profile.outline, profile.outline[1:] + profile.outline[:1])))


def _stock(part, *, skip_base=False):
    """Axis-aligned extrusions, in local part coordinates before edge finishing."""
    solids, cuts = [], []
    extrusions = [] if skip_base else [(part.profile, 0., part.thickness)]
    extrusions.extend((b["profile"], b["z0"], b["height"]) for b in part.bosses)
    for profile, z, height in extrusions:
        if not _rectangle(profile):
            return None
        x0, x1, y0, y1 = profile.bbox2d
        solids.append(((x0, x1), (y0, y1), (z, z + height)))
    for pk in part.pockets:
        if not _rectangle(pk["profile"]):
            return None
        x0, x1, y0, y1 = pk["profile"].bbox2d
        face = pk["face"]
        start = face_point(face, (x0, y0), part.bbox, pk["at"])
        end = face_point(face, (x1, y1), part.bbox, pk["at"])
        cuts.append(tuple(sorted((a, b - n * pk["depth"])) for a, b, n in zip(start, end, FACE_NORMAL[face])))
    return solids, cuts


def _span(stock, inst, radius):
    """Every cell intersecting the bore disk must enter at the same material face.

    Split transverse coordinates at stock and pocket boundaries. The solid
    intervals are constant inside a cell, even across the root of a boss.
    """
    solids, cuts = stock
    axis = next(k for k, n in enumerate(inst.normal) if n)
    origin, sign = inst.xyz[axis], inst.normal[axis]
    transverse = [k for k in range(3) if k != axis]
    boxes = [b for b in solids + cuts if all(b[k][0] < inst.xyz[k]+radius and
                                             b[k][1] > inst.xyz[k]-radius for k in transverse)]
    if not boxes:
        return None
    def cells(k):
        lo, hi = inst.xyz[k]-radius, inst.xyz[k]+radius
        edges = sorted({lo, hi, *(x for b in boxes for x in b[k] if lo < x < hi)})
        return [(a, b) for a, b in zip(edges, edges[1:])]

    exits = []
    for cell in product(*(cells(k) for k in transverse)):
        if math.hypot(*(max(a-inst.xyz[k], inst.xyz[k]-b, 0.) for k, (a, b) in zip(transverse, cell))) >= radius:
            continue
        def intervals(group):
            for box in group:
                if all(box[k][0] < (a+b)/2 < box[k][1] for k, (a, b) in zip(transverse, cell)):
                    yield sorted((origin-x)*sign for x in box[axis])
        material, removed = list(intervals(solids)), list(intervals(cuts))
        edges = sorted({x for span in material + removed for x in span})
        runs = []
        for a, b in zip(edges, edges[1:]):
            mid = (a+b)/2
            if any(l < mid < r for l, r in material) and not any(l < mid < r for l, r in removed):
                if runs and runs[-1][1] == a:
                    runs[-1][1] = b
                else:
                    runs.append([a, b])
        if len(runs) != 1 or abs(runs[0][0]) > 1e-7:
            return None
        exits.append(runs[0][1])
    return min(exits) if exits and max(exits)-min(exits) < 1e-7 else None


def local_bore_span(part, inst, radius):
    """A lateral bore entirely above/below the base only crosses bosses and cuts."""
    if part.base_type != "extrude":
        return None
    skip_base = not inst.normal[2] and (inst.xyz[2] - radius > part.thickness
                                       or inst.xyz[2] + radius < 0)
    stock = _stock(part, skip_base=skip_base)
    return _span(stock, inst, radius) if stock else None


def _bores(part, matrix, *, axial_hypothesis=False):
    if part.base_type != "extrude":
        return
    stock = _stock(part)
    # A constant-thickness plate can support a full axial seat even when
    # its finished perimeter cannot be represented by rectangular stock.
    seats = set()
    if stock is None and not axial_hypothesis and any(h.cbore or h.type == "clearance" for h in part.holes):
        seats = {r["target"] for r in plate_clearances(part) if r["wall_mm"] > 1e-7}
    side_walls = {r["target"] for r in side_drill_clearances(part)
                  if r["kind"] == "profile" and r["status"] == "separate"} if stock is None else set()
    paired = opposed_seats(part.holes, part.thickness)
    for h in part.holes:
        if h.slot or h.csink or h.intermediate_recesses or h.plate_box:
            continue
        diameter, shoulder = h.cbore or (None, 0.)
        for inst in h.instances:
            if (h.name, inst.index) in paired:
                continue
            end = h.depth
            if axial_hypothesis:
                # Hole definitions alone cannot prove supporting material or local depth.
                if not (h.type == "tapped" or diameter):
                    continue
            elif stock is None and h.through and (diameter or h.type == "clearance") and inst.normal[2]:
                if f"{h.name}[{inst.index}]" not in seats:
                    continue
                end = part.thickness
            elif stock is None and h.through and h.type == "tapped":
                end = local_bore_span(part, inst, h.nominal/2)
                if end is None:
                    continue
            elif stock is None:
                if (f"{h.name}[{inst.index}]" not in side_walls
                        or min(inst.xyz[2], part.thickness-inst.xyz[2]) <= h.drill/2):
                    continue
            else:
                span = _span(stock, inst, h.drill/2)
                if span is None or (not h.through and h.depth + h.drill_point_depth >= span):
                    continue
                if h.through:
                    end = span
                if diameter and (_span(stock, inst, diameter/2) or 0) <= shoulder:
                    continue
            if end <= shoulder:
                continue

            def point(depth):
                return apply(matrix, tuple(x - n * depth for x, n in zip(inst.xyz, inst.normal)))

            yield dict(feature=h.name, index=inst.index, type=h.type, through=h.through,
                       diameter_mm=h.drill, nominal_mm=h.nominal, seat_diameter_mm=diameter, mouth_mm=point(0),
                       shoulder_mm=point(shoulder), end_mm=point(end))


def axial_joint_candidates(assembly, parts):
    """Find axial counterbore/tap hypotheses even where stock spans are unresolved.

    Never use these rows for nominal_mounting coverage or delivery checks.
    """
    bores = {i.id: list(_bores(parts[i.source.source], i.transform, axial_hypothesis=True))
             for i in assembly.instances}
    found = _discover(bores, [], 1e-5)
    return dict(**found, stock_verified=False, production_release=False)


def _compare(site, role, bore):
    def at(distance):
        return tuple(x + n * distance for x, n in zip(site.entry_mm, site.inward))

    start, end = bore["mouth_mm"], bore["end_mm"]
    if role == "tap":
        if bore["type"] not in ("tapped", "simple"):
            return None
        if bore["through"] and math.dist(end, site.entry_mm) < math.dist(start, site.entry_mm):
            start, end = end, start
        return dict(entry_mm=math.dist(start, site.entry_mm), end_mm=math.dist(end, at(site.drill_depth_mm)),
                    diameter_mm=abs(bore["diameter_mm"] - site.drill_diameter_mm))
    if not bore["through"] or bore["type"] not in ("simple", "clearance", "counterbore"):
        return None
    if (site.hole_type == "counterbore") != (bore["seat_diameter_mm"] is not None):
        return None
    shoulder = at(-site.web_mm)
    if site.hole_type == "plain" and math.dist(start, site.entry_mm) < math.dist(end, site.entry_mm):
        start, end = end, start
    errors = dict(entry_mm=math.dist(end, site.entry_mm),
                  diameter_mm=abs(bore["diameter_mm"] - site.clearance_diameter_mm))
    if site.hole_type == "counterbore":
        errors.update(seat_diameter_mm=abs(bore["seat_diameter_mm"] - site.seat_diameter_mm),
                      mouth_mm=math.dist(start, at(-site.web_mm - site.seat_depth_mm)))
        start = bore["shoulder_mm"]
    errors["shoulder_mm"] = math.dist(start, shoulder)
    return errors


def _discover(bores, rows, tol):
    """Index tap entries independently of the declarations. Coincidence is not intent."""
    def cell(point):
        return tuple(math.floor(x / tol) for x in point)

    def key(name, bore):
        return name, bore["feature"], bore["index"]

    covered = {(key(r["tap"], r["matches"]["tap"]), key(r["plate"], r["matches"]["plate"]))
               for r in rows if not r["issues"]}
    taps = defaultdict(list)
    for name, holes in bores.items():
        for h in holes:
            if h["type"] == "tapped":
                taps[cell(h["mouth_mm"])].append((name, h))
                if h["through"]:
                    reverse = dict(h, mouth_mm=h["end_mm"], end_mm=h["mouth_mm"])
                    taps[cell(reverse["mouth_mm"])].append((name, reverse))
    candidates = []
    for plate, holes in bores.items():
        for h in holes:
            if not h["through"] or h["type"] not in ("simple", "clearance", "counterbore"):
                continue
            ends = [(h["end_mm"], h["shoulder_mm"])]
            if not h["seat_diameter_mm"]:
                ends.append((h["mouth_mm"], h["end_mm"]))
            for entry, shoulder in ends:
                web = math.dist(entry, shoulder)
                if web <= tol:
                    continue
                inward = tuple((a-b)/web for a, b in zip(entry, shoulder))
                for bucket in product(*(range(i-1, i+2) for i in cell(entry))):
                    for tap, drill in taps.get(bucket, ()):
                        if (tap == plate or math.dist(entry, drill["mouth_mm"]) > tol
                                or drill["nominal_mm"] >= h["diameter_mm"]):
                            continue
                        depth = math.dist(drill["end_mm"], drill["mouth_mm"])
                        if depth <= tol or math.dist(drill["end_mm"], [a + depth*n for a, n in zip(entry, inward)]) > tol:
                            continue
                        seat = h["seat_diameter_mm"]
                        site = MountingSite(tap=tap, plate=plate, entry_mm=entry, inward=inward,
                                            drill_diameter_mm=drill["diameter_mm"], drill_depth_mm=depth,
                                            clearance_diameter_mm=h["diameter_mm"], web_mm=web,
                                            hole_type="counterbore" if seat else "plain", seat_diameter_mm=seat,
                                            seat_depth_mm=math.dist(h["mouth_mm"], shoulder) if seat else None)
                        pair = key(tap, drill), key(plate, h)
                        candidates.append(dict(tap_feature=pair[0], plate_feature=pair[1],
                                               registered=pair in covered, site=site.model_dump(mode="json")))
    return dict(candidates=candidates, unregistered=sum(not c["registered"] for c in candidates),
                complete_schedule_verified=False)


def compare_schedule(required, declared):
    """Exact spec comparison, independent of geometric matching tolerance."""
    def key(s):
        return s.tap, s.plate, s.entry_mm

    expected = {key(s): s for s in required}
    if not expected or len(expected) != len(required):
        raise ValueError("expected a nonempty independent schedule with unique mounting locations")
    indices = defaultdict(list)
    for i, site in enumerate(declared):
        indices[key(site)].append(i)
    issues = []
    for i, site in enumerate(required):
        hits = indices.get(key(site), [])
        if len(hits) != 1:
            issues.append(dict(required_index=i, declared_indices=hits, reason="duplicate" if hits else "missing"))
        elif site != declared[hits[0]]:
            actual = declared[hits[0]].model_dump()
            required_values = site.model_dump()
            fields = sorted(k for k in required_values.keys() | actual.keys()
                            if required_values.get(k) != actual.get(k))
            issues.append(dict(required_index=i, declared_indices=hits, reason="mismatch", fields=fields))
    for location, hits in indices.items():
        if location not in expected:
            issues.append(dict(declared_indices=hits, reason="unexpected"))
    canonical = [s.model_dump(mode="json") for s in sorted(required, key=key)]
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return dict(required=len(required), issues=issues, declarations_match=not issues, sha256=digest)


def side_notches(base, tol=1e-7):
    """Rectangular side cuts spanning the full base thickness, in local coordinates."""
    if base.base_type != "extrude" or not base.pockets or base.bosses:
        return
    stock = _stock(base)
    if not stock:
        return
    body = stock[0][0]
    for pocket, cut in zip(base.pockets, stock[1], strict=True):
        normal = FACE_NORMAL[pocket["face"]]
        if normal[2] or pocket["at"] is not None or pocket.get("entry_flare"):
            continue
        depth = 0 if normal[0] else 1
        span = 1-depth
        floor = cut[depth][int(normal[depth] < 0)]
        low, high = cut[span]
        if (cut[2][0] <= tol and cut[2][1] >= base.thickness-tol
                and body[span][0] < low < high < body[span][1]
                and body[depth][0] < floor < body[depth][1]):
            yield pocket, cut, depth, floor


def _check_notch_limits(row, fit):
    row["notch_fit"] = fit.model_dump(mode="json")
    if row.get("axis") != fit.axis or "gaps_mm" not in row:
        row["status"] = "unverified"
        return
    # Both edges see the same translation with opposite signs. For guaranteed
    # fit they must each survive their own adverse endpoint of that interval.
    need = fit.required_gap_mm
    losses = [a + b for a, b in zip(fit.notch_inward_mm, fit.insert_outward_mm, strict=True)]
    available = [gap-loss for gap, loss in zip(row["gaps_mm"], losses, strict=True)]
    remaining = [gap-fit.offset_bound_mm for gap in available]
    if not all(math.isfinite(value) for value in remaining):
        row["status"] = "unverified"
        return
    short = [0. if math.isclose(gap, need, rel_tol=1e-12) else max(0., need-gap) for gap in remaining]
    if not all(math.isfinite(value) for value in short):
        row["status"] = "unverified"
        return
    limiting = min(available)
    feasible = limiting >= need or math.isclose(limiting, need, rel_tol=1e-12)
    row.update(remaining_mm=remaining, edge_shortfall_mm=short,
               max_offset_mm=max(0., limiting - need) if feasible else None)
    if row["status"] == "clear" and any(short):
        row["status"] = "insufficient"


def _edge_notches(sites, assembly, parts, tol):
    """Screen rectangular stock entering a full-thickness side notch in the tapped plate."""
    instances = {i.id: i for i in assembly.instances}
    checked = {}
    for index, site in enumerate(sites):
        tap, plate = instances.get(site.tap), instances.get(site.plate)
        if not tap or not plate:
            continue
        base, insert = parts[tap.source.source], parts[plate.source.source]
        if base.base_type != "extrude" or insert.base_type != "extrude" or not base.pockets:
            continue
        inverse = invert_rigid(tap.transform)
        entry = apply(inverse, site.entry_mm)
        for pocket, cut, depth, floor in side_notches(base):
            key = (tap.id, plate.id, pocket["name"])
            span = 1-depth
            low, high = cut[span]
            if (abs(entry[depth]-floor) > tol or not low <= entry[span] <= high
                    or not 0 <= entry[2] <= base.thickness):
                continue
            if key in checked:
                checked[key]["site_indices"].append(index)
                continue
            row = dict(tap=tap.id, plate=plate.id, notch=pocket["name"], axis="xy"[span],
                       limits_mm=[low, high], status="unverified", site_indices=[index])
            checked[key] = row
            placement = matmul(inverse, plate.transform)
            blocks = _stock(insert)
            # Project only blocks entering the notch depth and overlapping the
            # receiving plate thickness. Material removed later can reduce this envelope.
            if not blocks or any(max(map(abs, axis[:3])) < 1-1e-12 for axis in placement[:3]):
                continue
            intervals = []
            for box in blocks[0]:
                corners = [apply(placement, point) for point in product(*box)]
                bounds = [(min(values), max(values)) for values in zip(*corners)]
                if (min(bounds[depth][1], cut[depth][1])-max(bounds[depth][0], cut[depth][0]) > tol
                        and min(bounds[2][1], base.thickness)-max(bounds[2][0], 0.) > tol):
                    intervals.append(bounds[span])
            if intervals:
                start = min(a for a, _ in intervals)
                end = max(b for _, b in intervals)
                gaps = [start-low, high-end]
                row.update(envelope_mm=[start, end], gaps_mm=gaps,
                           status="overrun" if min(gaps) < -tol else "contact" if min(gaps) <= tol else "clear")
    for index, site in enumerate(sites):
        if not (fit := site.notch_fit):
            continue
        key = site.tap, site.plate, fit.notch
        row = checked.setdefault(key, dict(tap=site.tap, plate=site.plate, notch=fit.notch,
                                           status="unverified", site_indices=[]))
        if index not in row["site_indices"]:
            row.update(status="unverified", reason="notch_site_mismatch")
        elif "notch_fit" in row and row["notch_fit"] != fit.model_dump(mode="json"):
            row.update(status="unverified", reason="conflicting_notch_limits")
        elif "notch_fit" not in row:
            _check_notch_limits(row, fit)
    yield from checked.values()


def _notch_options(notches, assembly, parts):
    """Intersect the edge constraints of every declared fit on a shared part feature."""
    sources = {i.id: i.source.source for i in assembly.instances}
    groups = defaultdict(list)
    for row in notches:
        groups[sources.get(row["tap"]), row["notch"]].append(row)
    for (source, name), rows in groups.items():
        if not any(r["status"] in ("insufficient", "contact", "overrun") for r in rows):
            continue
        if any(r["status"] == "unverified" or "edge_shortfall_mm" not in r for r in rows):
            continue
        if {r["tap"] for r in rows} != {key for key, value in sources.items() if value == source}:
            continue
        axis = rows[0]["axis"]
        low, high = rows[0]["limits_mm"]
        outer_low, outer_high = _stock(parts[source])[0][0]["xy".index(axis)]
        # Positive demand requires expansion. Negative demand permits that edge
        # to move inward if the opposite edge needs more room at fixed width.
        demands = [[short or min(0., r["notch_fit"]["required_gap_mm"] - gap)
                    for short, gap in zip(r["edge_shortfall_mm"], r["remaining_mm"], strict=True)]
                   for r in rows]
        left, right = map(max, zip(*demands))
        if max(left, right) <= 0:
            continue
        candidates = []
        def propose(mode, delta_low, delta_high):
            start, end = low + delta_low, high + delta_high
            if not outer_low < start < end < outer_high:
                return
            candidates.append(dict(mode=mode, limits_mm=[start, end], width_mm=end-start,
                                   edge_delta_mm=[delta_low, delta_high],
                                   from_low_dimension_delta_mm=-delta_low,
                                   stock_remaining_mm=[start-outer_low, outer_high-end]))

        if right <= -left:
            shift = min(-left, max(0., right))
            propose("fixed_width", shift, shift)
        propose("expand_only", -max(left, 0.), max(right, 0.))
        radius = max(left, right)
        if left != right:
            propose("fixed_center", -radius, radius)
        yield dict(source=source, notch=name, axis=axis, limits_mm=[low, high],
                   site_indices=sorted(i for r in rows for i in r["site_indices"]),
                   candidates=candidates, requires_recheck=True)


def nominal_mounting(sites, assembly, parts):
    """Use component IDs, including each occurrence of repeated parts. No area or strength inference."""
    tol = 1e-5
    bores = {i.id: list(_bores(parts[i.source.source], i.transform)) for i in assembly.instances}
    used = defaultdict(list)
    rows = []
    for index, site in enumerate(sites):
        row = dict(index=index, tap=site.tap, plate=site.plate, issues=[], matches={})
        rows.append(row)
        if site.drill_profile or site.clearance_groove:
            row["issues"].append("profile_requires_native_review")
            continue
        for role in ("tap", "plate"):
            key = getattr(site, role)
            if key not in bores:
                row["issues"].append(role + "_instance_missing")
                continue
            candidates = []
            for bore in bores[key]:
                errors = _compare(site, role, bore)
                if errors is not None:
                    candidates.append(dict(feature=bore["feature"], index=bore["index"],
                                           errors_mm=errors, max_error_mm=max(errors.values())))
            hits = [c for c in candidates if c["max_error_mm"] <= tol]
            if len(hits) != 1:
                row["issues"].append(role + ("_ambiguous" if hits else "_unverified"))
                if candidates:
                    row.setdefault("nearest", {})[role] = min(candidates, key=lambda c: c["max_error_mm"])
                continue
            hit, = hits
            row["matches"][role] = hit
            used[key, hit["feature"], hit["index"]].append((row, role))
    for refs in used.values():
        if len(refs) > 1:
            for row, role in refs:
                row["issues"].append(role + "_reused")
    notches = list(_edge_notches(sites, assembly, parts, tol))
    options = list(_notch_options(notches, assembly, parts)) if not any(r["issues"] for r in rows) else []
    return dict(total=len(rows), matched=sum(not r["issues"] for r in rows), sites=rows,
                notch_options=options,
                edge_notches=notches, notch_hold=any(r["status"] != "clear" for r in notches),
                discovery=_discover(bores, rows, tol), tolerance_mm=tol, native_verified=False)

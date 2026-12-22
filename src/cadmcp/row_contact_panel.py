"""Test a repeating counterbored foot against an existing seat and a separate trial panel."""
from collections import Counter
import hashlib
import math

from .ir.assembly import MountingSite
from .ir.assembly_resolve import apply, invert_rigid, matmul, translate
from .row_registration import EPS, _delta, _direction, _gauge
from .stepped_joint import _dot, _rigid_matrix


def _attach(holes, matrix, pattern, shift):
    matches = {}
    for hole in holes:
        entry, = hole["entries_mm"]
        exit_, = hole["exits_mm"]
        p = apply(matrix, exit_)
        normal = _direction(apply(matrix, entry), p)
        hits = []
        for j, target in enumerate(pattern):
            if target["kind"] != "through":
                continue
            a, b = target["start_local_mm"], target["end_local_mm"]
            for face, back in ((a, b), (b, a)):
                error = math.dist(_delta(p, shift), face)
                if (error <= EPS and math.dist(normal, _direction(face, back)) <= 1e-8
                        and target["diameter_mm"]+EPS < hole["bore_diameter_mm"]):
                    hits.append((j, error))
        if len(hits) != 1 or hits[0][0] in matches:
            return {}
        idx, error = hits[0]
        matches[idx] = dict(face=hole["shoulder_face"], point_mm=p, normal=normal,
                            clearance_mm=hole["bore_diameter_mm"], error_mm=error)
    return matches


def _options(study, indices):
    # Restrict the unmodified-seat checks to axes actually joined to this foot.
    options = []
    for trial in study["trials"]:
        changes = [h for station in trial["missing"] for h in station["pattern_indices"] if h in indices]
        stock = Counter(h["status"] for st in trial["missing"] for h in st.get("stock", [])
                        if h["pattern_index"] in indices)
        if sum(stock.values()) < len(changes):
            stock["unchecked"] = len(changes)-sum(stock.values())
        options.append(dict(anchor=trial["anchor"], first_shift_mm=trial["first_shift_mm"],
                            unmatched=len(changes), stock=dict(stock),
                            direct_reuse=not changes, solid_at_all_new_axes=stock["solid"] == len(changes)))
    return options


def _other_rims(matrix, matches, foot_rims, seat_rims):
    """Expose extra circular openings even when their depth or purpose is unknown."""
    face = next(iter(matches.values()))
    normal, center = face["normal"], face["point_mm"]
    records = []
    for rim in foot_rims:
        point = apply(matrix, rim["rim_center_mm"])
        inward = [_dot(row[:3], rim["inward"]) for row in matrix[:3]]
        if (abs(_dot(_delta(point, center), normal)) > EPS or math.dist(inward, normal) > 1e-8
                or any(math.dist(point, m["point_mm"]) <= EPS for m in matches.values())):
            continue
        aligned = [item for item in seat_rims if math.dist(point, item["rim_center_mm"]) <= EPS
                   and math.dist(normal, [-x for x in item["inward"]]) <= 1e-8]
        records.append(dict(center_local_mm=point, member_diameter_mm=rim["pilot_diameter_mm"],
                            seat_diameters_mm=[r["pilot_diameter_mm"] for r in aligned],
                            member_edges=rim["rim_edges"], seat_edges=[r["rim_edges"] for r in aligned],
                            function_verified=False))
    return records


def _sites(matches, holes, pattern, seat, foot):
    """Measured counterbore to through pilot, in the original seat's local coordinates."""
    by_face = {h["shoulder_face"]: h for h in holes}
    sites = []
    for i, match in sorted(matches.items()):
        cut = by_face[match["face"]]
        web, = cut["observed_webs_mm"]
        depth, = cut["observed_depths_mm"]
        bore = pattern[i]
        site = MountingSite(tap=seat, plate=foot, entry_mm=match["point_mm"],
                            inward=[-x for x in match["normal"]],
                            drill_diameter_mm=round(bore["diameter_mm"], 8),
                            drill_depth_mm=round(bore["straight_depth_mm"], 8),
                            clearance_diameter_mm=round(match["clearance_mm"], 8),
                            web_mm=round(web, 8), seat_diameter_mm=round(cut["seat_diameter_mm"], 8),
                            seat_depth_mm=round(depth, 8))
        sites.append(site.model_dump(mode="json"))
    return sites


def _hardware_review(data, keys, poses, local, basis, sites):
    """Disjoint boxes exclude occupation. Intersecting boxes cannot establish a fastener match."""
    from .learn.step_pair import _bounds, _mounted, _read

    shape = _read(data)
    envelopes = []
    for site in sites:
        x, y, z = apply(basis, site["entry_mm"])
        r = site["seat_diameter_mm"]/2
        # Bound the entire stack with the widest diameter, including the pilot.
        envelopes.append(((x-r, y-r, z-site["drill_depth_mm"]),
                          (x+r, y+r, z+site["web_mm"]+site["seat_depth_mm"])))
    rows = []
    for key in sorted(keys):
        matrix = matmul(basis, matmul(local, _rigid_matrix(poses[key])))
        lo, hi = _bounds(_mounted(shape, matrix[:3]))
        if not all(math.isfinite(x) for x in (*lo, *hi)):
            raise ValueError("invalid hardware bounds")
        gaps = [math.hypot(*(max(0., a-y, x-b) for a, b, x, y in zip(lo, hi, low, high)))
                for low, high in envelopes]
        rows.append(dict(instance=key, bounds_mm=[lo, hi], minimum_box_gap_mm=min(gaps),
                         unresolved_site_indices=[i for i, gap in enumerate(gaps) if gap <= EPS]))
    return dict(source_sha256=hashlib.sha256(data).hexdigest(), instances=rows, frame="contact",
                pairs_checked=len(keys)*len(sites), all_separate=all(not r["unresolved_site_indices"] for r in rows),
                installation_verified=False, production_release=False)


def compare_contacts(result, contacts, poses, seat_frame, seat, member, count, panel, built, project, revision,
                     passages=None, *, seat_key=None, hardware=(), hardware_data=None, thread=None):
    from .learn.step_pair import _bounds, _common, _mounted, _read
    from .learn.step_shoulders import measure_step_shoulders
    from .contact_passages import bind_paths, extend_panel, thread_panel

    measured = measure_step_shoulders(member)
    holes = measured["candidates"]
    study = result["work_seat"]
    out = dict(source_sha256=measured["sha256"], matches=[], issues=[], production_release=False,
               thread_verified=False, strength_verified=False, installation_verified=False)
    if result["issues"] or len(holes) != 4 or study.get("holes_per_station", 0) < 4:
        out["issues"].append("unresolved_four_hole_interface")
        return out
    pitch = result["modules"]["pitch_mm"]
    axis = study["axis_local"]
    local = invert_rigid(_rigid_matrix(seat_frame))
    order = result["modules"]["order"]
    foot, stock = _read(member), _read(seat)
    seat_measured = measure_step_shoulders(seat)
    indices = None
    sites = []
    for i, module in enumerate(order):
        key = contacts[module]
        matrix = matmul(local, _rigid_matrix(poses[key]))
        shift = [v*i*pitch for v in axis]
        matches = _attach(holes, matrix, study["pattern"], shift)
        if not matches or (indices is not None and indices != set(matches)):
            out["issues"].append("contact_mismatch")
            return out
        indices = set(matches)
        if i == 0:
            reference = matrix
        elif any(math.dist(a[:3], b[:3]) > 1e-8 or abs(a[3]-b[3]-d) > EPS
                 for a, b, d in zip(matrix[:3], reference[:3], shift)):
            out["issues"].append("inconsistent_contact_pose")
            return out
        body = _mounted(foot, matrix[:3])
        if _common(body, stock) > 1e-6:
            out["issues"].append("contact_penetrates_seat")
            return out
        extras = _other_rims(matrix, matches, measured["planar_rims"], seat_measured["planar_rims"])
        paths = bind_paths(extras, matrix, measured, seat_measured)
        if seat_key:
            sites.extend(_sites(matches, holes, study["pattern"], seat_key, key))
        out["matches"].append(dict(instance=key, axes={str(j): h for j, h in matches.items()},
                                   omitted_rims=extras, open_paths=paths))
    out["open_path_count"] = sum(len(m["open_paths"]) for m in out["matches"])
    out["omitted_rim_count"] = sum(len(m["omitted_rims"]) for m in out["matches"])
    out["options"] = _options(study, indices)
    out["unconfirmed_pattern_indices"] = sorted(set(range(study["holes_per_station"]))-indices)
    first = list(out["matches"][0]["axes"].values())
    normal = first[0]["normal"]
    if abs(_dot(axis, normal)) > 1e-8 or any(math.dist(normal, h["normal"]) > 1e-8 for h in first):
        out["issues"].append("contact_normal")
        return out
    across = [normal[i-2]*axis[i-1]-normal[i-1]*axis[i-2] for i in range(3)]
    center = [sum(h["point_mm"][i] for h in first)/4 for i in range(3)]
    basis = _rigid_matrix([[*v, -_dot(v, center)] for v in (axis, across, normal)]+[[0, 0, 0, 1]])
    if sites:
        out["mounting_sites"] = sites
    if hardware:
        out["hardware"] = _hardware_review(hardware_data, hardware, poses, local, basis, sites)
    bounds = _bounds(_mounted(foot, matmul(basis, reference)[:3]))
    lo, hi = bounds
    out.update(first_center_mm=center, local_to_contact=basis, contact_bounds_mm=bounds,
               projected_gap_mm=pitch-(hi[0]-lo[0]))
    if abs(lo[2]) > EPS:
        out["issues"].append("nonplanar_contact_base")
    if out["projected_gap_mm"] < EPS:
        out["issues"].append("contact_envelopes_not_separated")
    if not panel or out["issues"]:
        return out
    if not 1 <= count <= 24:
        raise ValueError("one to 24 stations per contact panel")
    if len({round(h["clearance_mm"], 6) for h in first}) != 1:
        out["issues"].append("mixed_contact_clearance")
        return out
    bores = [study["pattern"][i]["diameter_mm"] for i in indices]
    points = [(apply(basis, h["point_mm"]), h["face"]) for h in first]
    dx, dy = [2*max(abs(point[i]) for point, _ in points) for i in (0, 1)]
    if max(bores)-min(bores) > EPS or min(dx, dy) < EPS:
        out["issues"].append("mixed_or_degenerate_contact_pattern")
        return out
    uniform = abs(dx-pitch/2) <= EPS
    trial = _gauge(panel, 2*count if uniform else count, pitch/2 if uniform else pitch,
                   dy, min(bores), None if passages else built, project, revision, contact=True,
                   column_gap=None if uniform else dx)
    trial["column_gap_mm"] = dx
    out["panel"] = trial
    if "job" not in trial:
        return out
    left = (count-1)*pitch/2
    end_x, end_y = trial["length_mm"]/2, trial["width_mm"]/2
    if min(end_x-left+lo[0], end_x-left-hi[0], end_y+lo[1], end_y-hi[1]) < -EPS:
        trial["issues"].append("foot_overhang")
    remaining = [(i+1, face, (x+i*pitch-left, y, z)) for i in range(count) for (x, y, z), face in points]
    projected = []
    for x, y in trial["centers_mm"]:
        hits = [h for h in remaining if math.dist(h[2], (x, y, 0)) <= EPS]
        if len(hits) != 1:
            trial["issues"].append("contact_projection")
            break
        hit, = hits
        remaining.remove(hit)
        projected.append(dict(station=hit[0], shoulder_face=hit[1], xy_mm=[x+end_x, y+end_y],
                              error_mm=math.dist(hit[2], (x, y, 0))))
    if not trial["issues"]:
        trial.update(projection=projected, stations=count, station_pitch_mm=pitch)
        placements = [matmul(translate(i*pitch-left, 0, panel.thickness_mm), matmul(basis, reference))
                      for i in range(count)]
        trial["panel_from_foot_mm"] = placements
        if passages:
            extend_panel(out, passages, panel, built)
        if thread and not trial["issues"]:
            thread_panel(out, thread, panel)
        if built is not None and not trial["issues"]:
            # The positive projected gap above separates every pair of feet.
            # Check each foot independently against the actual exported panel.
            volume = [_common(_mounted(foot, m[:3]), built) for m in placements]
            trial["overlap_mm3"] = volume
            if any(not math.isfinite(v) or not 0 <= v <= 1e-6 for v in volume):
                trial["issues"].append("panel_contact_overlap")
    if trial["issues"]:
        del trial["job"]
    return out

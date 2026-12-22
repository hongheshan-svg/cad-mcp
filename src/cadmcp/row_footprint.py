"""Screen unchanged round-hole groups on a work seat against proposed station rows."""
import math
from collections import Counter

from .ir.assembly_resolve import apply, invert_rigid
from .row_registration import EPS, _delta
from .stepped_joint import _dot, _rigid_matrix


def _holes(measured):
    # One entry per complete cylindrical bore. Use both ends, independent of
    # which planar face the STEP reader visited first. Blind mouths are directed.
    for left, right in measured["plane_to_plane_bores"]:
        if not left["identified_shoulder"] and not right["identified_shoulder"]:
            yield ("through", left["pilot_diameter_mm"], left["rim_center_mm"], right["rim_center_mm"],
                   left["straight_depth_mm"])
    for bore in measured["blind_pilots"]:
        yield ("blind", bore["pilot_diameter_mm"], bore["rim_center_mm"], bore["tip"]["apex_mm"],
               bore["straight_depth_mm"])


def _same(reference, candidate, shift):
    kind, diameter, a, b, depth = reference
    other, size, c, d, length = candidate
    if kind != other or abs(diameter-size) > EPS or abs(depth-length) > EPS:
        return False
    x, y = _delta(c, shift), _delta(d, shift)
    return ((math.dist(a, x) <= EPS and math.dist(b, y) <= EPS) or
            (kind == "through" and math.dist(a, y) <= EPS and math.dist(b, x) <= EPS))


def check_footprint(registration, frame, data, count):
    from .learn.step_shoulders import measure_step_shoulders

    measured = measure_step_shoulders(data)
    holes = list(_holes(measured))
    result = dict(sha256=measured["sha256"], round_holes=len(holes), issues=[], trials=[],
                  function_verified=False, fit_verified=False, production_release=False)
    local = invert_rigid(_rigid_matrix(frame))
    work, supports = registration["modules"], registration["supports"]
    if registration["different_pitch"] is None:
        result["issues"].append("unresolved_station_row")
        return result
    pitch = work["pitch_mm"]
    origin = apply(local, work["origin_mm"])
    axis = [_dot(row[:3], work["axis"]) for row in local[:3]]
    n = len(work["order"])
    if len(holes) > 512:
        raise ValueError("work seat round hole limit exceeded")

    def offset(hole):
        center = [(a+b)/2 for a, b in zip(hole[2], hole[3])]
        return _dot(_delta(center, origin), axis)

    def find(hole, distance):
        shift = [distance*x for x in axis]
        matches = [i for i, candidate in enumerate(holes) if _same(hole, candidate, shift)]
        if len(matches) > 1:
            raise ValueError("ambiguous work seat hole match")
        return matches[0] if matches else None

    # Exclude pitch boundaries, where two adjacent stations could share a feature.
    first = [h for h in holes if abs(offset(h)) < pitch/2-EPS]
    if len(first) > 64:
        raise ValueError("too many work seat features in one pitch")
    pattern = [h for h in first if all(find(h, i*pitch) is not None for i in range(n))]
    result.update(origin_local_mm=origin, axis_local=axis, holes_per_station=len(pattern),
                  unmatched_in_first=len(first)-len(pattern),
                  pattern=[dict(kind=k, diameter_mm=d, start_local_mm=a, end_local_mm=b,
                                straight_depth_mm=l) for k, d, a, b, l in pattern])
    if len(pattern) < 2:
        result["issues"].append("insufficient_repeated_holes")
        return result
    # Even an arbitrary longitudinal shift cannot reuse more *disjoint*
    # complete groups than the identified stock of each kind allows.
    available = Counter(h[0] for h in holes)
    needed = Counter(h[0] for h in pattern)
    upper = min(available[k]//v for k, v in needed.items())
    result.update(identified_by_kind=dict(available), per_station_by_kind=dict(needed),
                  disjoint_group_upper_bound=upper)
    if upper < n:
        raise ValueError("repeated work seat groups share holes")
    if count is None:
        return result
    if not 1 <= count <= 128:
        raise ValueError("work seat trial requires 1 to 128 stations")
    if upper < count:
        result["issues"].append("insufficient_identified_holes")
    span = (count-1)*pitch
    support_center = _dot(_delta(supports["origin_mm"], work["origin_mm"]), work["axis"])
    support_center += supports["span_mm"]*_dot(supports["axis"], work["axis"])/2
    delta = work["span_mm"]-span
    for name, start in (("first", 0.), ("last", delta), ("middle", delta/2),
                        ("support_middle", support_center-span/2)):
        used = set()
        complete, missing = [], []
        for i in range(count):
            hits = [find(h, start+i*pitch) for h in pattern]
            for j in hits:
                if j is not None:
                    if j in used:
                        raise ValueError("work seat hole assigned twice")
                    used.add(j)
            if None in hits:
                missing.append(dict(station=i+1, holes=hits.count(None),
                                    pattern_indices=[j for j, hit in enumerate(hits) if hit is None]))
            else:
                complete.append(i+1)
        result["trials"].append(dict(anchor=name, first_shift_mm=start, complete=complete, missing=missing,
                                     matched_holes=len(used), required_holes=count*len(pattern)))
    if all(t["missing"] for t in result["trials"]):
        result["issues"].append("no_tested_anchor_reuses_full_pattern")
    return result


def screen_stock(study, pitch, data):
    """Intersect unmatched straight segments with present material, never cut the part."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .learn.step_pair import _bounds, _common, _read

    missing = [(trial, station) for trial in study["trials"] for station in trial["missing"]]
    if not missing:
        return
    if sum(s["holes"] for _, s in missing) > 128:
        study["issues"].append("stock_screen_limit")
        return
    shape = _read(data)
    lo, hi = _bounds(shape)
    for trial, station in missing:
        distance = trial["first_shift_mm"]+(station["station"]-1)*pitch
        station["stock"] = []
        for idx in station["pattern_indices"]:
            h = study["pattern"][idx]
            start = [a+distance*b for a, b in zip(h["start_local_mm"], study["axis_local"])]
            axis = gp_Dir(*_delta(h["end_local_mm"], h["start_local_mm"]))
            r, length = h["diameter_mm"]/2, h["straight_depth_mm"]
            probe = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*start), axis), r, length).Shape()
            lower, upper = _bounds(probe)
            volume = math.pi*r*r*length
            if any(a > d or c > b for a, b, c, d in zip(lo, hi, lower, upper)):
                status, common = "outside_bounds", 0.
            else:
                common = _common(probe, shape)
                tol = max(1e-7, volume*1e-7)
                if not math.isfinite(common) or common < -tol or common > volume+tol or volume <= 2*tol:
                    raise ValueError("unresolved work seat intersection volume")
                status = ("empty" if common <= tol else
                          "solid" if volume-common <= tol else "partial")
            station["stock"].append(dict(pattern_index=idx, start_local_mm=start, status=status,
                                         material_mm3=common, probe_mm3=volume))

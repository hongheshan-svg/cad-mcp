"""Check two declared internal conical bands and a blind hole's flat end.

The caller supplies the resolved tap occurrence, including its own local faces.
Cylinder coverage, occurrence identity and cross-site reuse belong to the caller.
"""
import math

from . import stepped_joint as joint


def _cone_area(d1, d2, height):
    return math.pi * (d1 + d2) / 2 * math.hypot(height, (d1 - d2) / 2)


def _record(result, label, target, candidates):
    hits = [c["face"] for c in candidates if not c["reasons"]]
    result["matches"][label] = hits
    result[label] = dict(expected=target, candidates=candidates)
    if not candidates:
        result["issues"].append(label + "_missing")
    elif len(candidates) > 1:
        result["issues"].append(label + "_ambiguous")
    else:
        result["issues"].extend(label + "_" + reason for reason in candidates[0]["reasons"])
        if hits:
            return candidates[0]
    return None


def check_drill_profile(part, site, tol):
    """Compare measured local faces to the declared profile in assembly mm.

    Only internal cones with two full circular rims and single-boundary planar
    disks are admissible inputs. Empty issues explain these three faces only.
    """
    profile = site.get("drill_profile")
    if not isinstance(profile, dict) or site["tap"] == site["plate"]:
        raise ValueError("expected a declared drill profile on a distinct tap occurrence")
    entry = joint._numbers(site["entry_mm"], 3)
    inward = joint._unit(site["inward"])
    outward = [-v for v in inward]
    tol, drill, depth, mouth, start, end, tip = joint._numbers([
        tol, site["drill_diameter_mm"], site["drill_depth_mm"],
        profile.get("mouth_diameter_mm"), profile.get("entrance_depth_mm"),
        profile.get("end_depth_mm"), profile.get("end_diameter_mm")], 7)
    if tol <= 0 or min(start, depth - start, end - depth, tip, drill - tip, mouth - drill) <= 2 * tol:
        raise ValueError("invalid or indistinguishable drill profile dimensions")
    # Preserve the existing archive comparison precision even when the general
    # mounting tolerance is larger. These are nominal geometry comparisons.
    eps = min(tol, 1e-5)
    matrix = part["transform_mm"]
    # Exercise the same rigid-transform validation as the independent wall check.
    list(joint._walls(dict(transform_mm=matrix, cylinders=[])))
    cones, disks = part.get("cones", []), part.get("disks", [])
    if not isinstance(cones, list) or not isinstance(disks, list):
        raise ValueError("expected cone and disk face arrays")

    def point(offset):
        return joint._numbers([p + offset * v for p, v in zip(entry, inward)], 3)

    def transform(xyz, weight):
        vector = joint._unit(xyz) if not weight else joint._numbers(xyz, 3)
        return joint._numbers([joint._dot(row, [*vector, weight]) for row in matrix[:3]], 3)

    result = dict(status="hold", production_release=False, issues=[], matches={},
                  tolerance_mm=eps, tap=site["tap"])
    bands = {}
    for label, lo, hi, d1, d2 in (("entrance", 0., start, mouth, drill),
                                  ("end_cone", depth, end, drill, tip)):
        p, q = point(lo), point(hi)
        target = dict(offsets_mm=[lo, hi], diameters_mm=[d1, d2], area_mm2=_cone_area(d1, d2, hi - lo),
                      included_angle_deg=2 * math.degrees(math.atan2((d1 - d2) / 2, hi - lo)))
        candidates = []
        for index, face in enumerate(cones):
            rims = face.get("circular_rims", [])
            if len(rims) != 2:
                continue
            # A circular edge has an unoriented axis. Its order in the B-rep
            # need not follow the direction of drilling.
            measured = [(transform(r["center_mm"], 1), r) for r in rims]
            measured.sort(key=lambda item: joint._dot(item[0], inward))
            (a, rim1), (b, rim2) = measured
            if math.dist(a, p) > eps or math.dist(b, q) > eps:
                continue
            r, s, area = joint._numbers([rim1["radius_mm"], rim2["radius_mm"], face["area_mm2"]], 3)
            axes = [transform(rim["axis"], 0) for rim in (rim1, rim2)]
            reasons = []
            if any(min(math.dist(v, inward), math.dist(v, outward)) > 1e-7 for v in axes):
                reasons.append("axis")
            if math.dist([y - x for x, y in zip(a, b)], [u * (hi - lo) for u in inward]) > eps:
                reasons.append("span")
            if abs(2 * r - d1) > eps or abs(2 * s - d2) > eps:
                reasons.append("diameter")
            if (not math.isclose(area, target["area_mm2"], rel_tol=1e-6)
                    or not math.isclose(area, _cone_area(2 * r, 2 * s, math.dist(a, b)), rel_tol=1e-6)):
                reasons.append("area")
            candidates.append(dict(face=index, centers_mm=[a, b], diameters_mm=[2 * r, 2 * s],
                                   area_mm2=area, reasons=reasons))
        bands[label] = _record(result, label, target, candidates)

    # Opposite errors can put both rims within tolerance of the nominal axis
    # while leaving the measured surfaces more than one tolerance apart.
    entrance, terminal = bands["entrance"], bands["end_cone"]
    if entrance and terminal:
        a, b = entrance["centers_mm"][1], terminal["centers_mm"][0]
        if (math.dist([y - x for x, y in zip(a, b)], [u * (depth - start) for u in inward]) > eps
                or abs(entrance["diameters_mm"][1] - terminal["diameters_mm"][0]) > eps):
            result["issues"].append("drill_profile_alignment")

    target = dict(center_mm=point(end), normal=outward, diameter_mm=tip, area_mm2=math.pi * (tip / 2)**2)
    candidates = []
    for index, disk in enumerate(disks):
        center = transform(disk["center_mm"], 1)
        if math.dist(center, target["center_mm"]) > eps:
            continue
        normal = transform(disk["normal"], 0)
        dia, area = joint._numbers([disk["diameter_mm"], disk["area_mm2"]], 2)
        reasons = []
        if math.dist(normal, outward) > 1e-7:
            reasons.append("normal")
        if abs(dia - tip) > eps:
            reasons.append("diameter")
        if (not math.isclose(area, target["area_mm2"], rel_tol=1e-6)
                or not math.isclose(area, math.pi * (dia / 2)**2, rel_tol=1e-6)):
            reasons.append("area")
        if terminal and (math.dist(center, terminal["centers_mm"][1]) > eps
                         or abs(dia - terminal["diameters_mm"][1]) > eps):
            reasons.append("rim")
        candidates.append(dict(face=index, center_mm=center, normal=normal,
                               diameter_mm=dia, area_mm2=area, reasons=reasons))
    _record(result, "bottom_disk", target, candidates)
    return result

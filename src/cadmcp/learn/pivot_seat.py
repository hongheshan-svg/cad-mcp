"""Classify a nominal closed contact without exempting it from the clearance check."""
import math

from ..ir.assembly_resolve import rotate_xyz
from ..jaw_fit import _area, _each
from ..jaw_pickup import _face_area, _planes
from ..pivot_sweep import transform
from .paired_span import _EPS
from .step_pair import _mounted
from .translation import _gap


def _patch(first, second, index, sign, at, *, detail=None):
    # Map the positive coordinate onto +Y for the existing planar-face extractor.
    rotation = ((0, 0, 90), (0, 0, 0), (-90, 0, 0))[index]
    matrix = rotate_xyz(*rotation)[:3]
    faces = [list(_planes(_mounted(part, matrix, copy=False), normal, at))
             for part, normal in ((first, -sign), (second, sign))]
    if len(faces[0])*len(faces[1]) > 256:
        return None
    hits = [(a, b, area) for a in faces[0] for b in faces[1] if (area := _area(a, b)) > 1e-8]
    if detail is not None:
        detail["contact_face_pairs"] = len(hits)
        # Only report an edge reserve when a single complete stop face
        # lies on one panel face. Include inner wires (holes) in the limit.
        if len(hits) == 1:
            from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
            from OCP.BRepCheck import BRepCheck_Analyzer
            from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE

            host, stop, area = hits[0]
            if math.isclose(_face_area(stop), area, abs_tol=1e-8, rel_tol=1e-9):
                cut = BRepAlgoAPI_Cut(stop, host)
                if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
                    raise ValueError("cannot establish contact footprint")
                if not any(True for _ in _each(cut.Shape(), TopAbs_FACE)):
                    edges = list(_each(host, TopAbs_EDGE))
                    if 0 < len(edges) <= 256:
                        detail["stop_to_panel_edge_mm"] = min(_gap(e, stop) for e in edges)
    return math.fsum(area for _, _, area in hits)


def _release(axis, group, fixed_box, i, sign, initial, target):
    """A lower bound for signed separation in the rotating frame through a quarter turn."""
    turn = abs(group.turn_deg)
    if turn > 90 or axis == i or initial < -_EPS:
        return None
    # n points from fixed to moving. In the moving frame a fixed point
    # projects to a*cos(t) - b*sin(t), a=n.r, b=direction*n.(axis cross r).
    # cos and sin are nonnegative here, so bound a from above and b from below.
    p = group.pivot_mm
    j = 3-axis-i
    orient = 1 if i == (axis+2) % 3 else -1
    direction = sign*orient*(1 if group.turn_deg > 0 else -1)
    a = max(sign*(v[i]-p[i]) for v in fixed_box)
    b = min(direction*(v[j]-p[j]) for v in fixed_box)
    # a*(1-cos(t)) + b*sin(t) >= rate*sin(t) for 0 <= t <= turn.
    rate = b+min(a, 0.)*math.tan(math.radians(turn)/2)
    if rate <= 0:
        return None
    result = dict(sine_coefficient_mm=rate, start_margin_mm=initial, clearance_from_deg=None)
    needed = (target+2*_EPS-initial)/rate
    if needed <= math.sin(math.radians(turn)):
        start = math.ceil(math.degrees(math.asin(max(0., needed)))*1000)/1000
        if start <= turn:
            result.update(clearance_from_deg=start, tail_lower_bound_mm=initial+rate*math.sin(math.radians(start)))
    return result


def review(row, groups, axis, src, boxes, target):
    if len(row["axes"]) != 1 or row["status"] != "clearance_hold" or not row.get("probes"):
        return None
    first = row["probes"][0]
    if first["gap_mm"] > _EPS or first["overlap_mm3"] or any(first["degrees"].values()):
        return None
    keys = row["pair"]
    moving, fixed = keys if keys[0] in groups else keys[::-1]
    group = groups[moving]
    for i in range(3):
        for sign in (1, -1):
            start = boxes[moving][int(sign < 0)][i]
            plane = boxes[fixed][int(sign > 0)][i]
            initial = sign*(start-plane)
            if abs(initial) > _EPS:
                continue
            detail = {}
            area = _patch(src[moving], src[fixed], i, sign, plane, detail=detail)
            if area is None or area <= 1e-8:
                continue
            result = dict(moving=moving, fixed=fixed, axis="XYZ"[i], normal_sign=sign,
                          initial_patch_mm2=area, status="unresolved", intent_verified=False, **detail)
            release = _release(axis, group, boxes[fixed], i, sign, initial, target)
            if release:
                if any(p["gap_mm"]+_EPS < initial+release["sine_coefficient_mm"]*
                       math.sin(math.radians(abs(p["degrees"][group.name]))) for p in row["probes"]):
                    raise ValueError("stop projection contradicts sampled gap")
                return dict(result, status="opening_bound", **release)
            if i == axis:
                areas = []
                for p in row["probes"][1:]:
                    angle = p["degrees"][group.name]
                    pose = transform(axis, group.pivot_mm, angle)
                    part = _mounted(src[moving], pose, copy=False)
                    patch = _patch(part, src[fixed], i, sign, plane)
                    areas.append(dict(turn_deg=angle, patch_mm2=patch))
                result["other_poses"] = areas
                if any((a["patch_mm2"] or 0.) > 1e-8 for a in areas):
                    result["status"] = "sliding_risk"
            return result
    return dict(moving=moving, fixed=fixed, status="no_patch_verified", intent_verified=False)

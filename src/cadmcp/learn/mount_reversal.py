"""Compare alternative planar fits on the same axes using the moving STEP solid."""
import hashlib
import math

from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from ..mount_search import MountSearch, search_mounting_poses
from .step_pair import _bounds, _common, _mounted, _read, _volume


def _pose(solid, fit):
    matrix = matmul(translate(*fit["translation_mm"], 0), rotate_xyz(0, 0, fit["angle_deg"]))
    return _mounted(solid, matrix[:3])


def _difference(a, b, expected, epsilon):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    op = BRepAlgoAPI_Cut(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid directional difference")
    solids = TopExp_Explorer(op.Shape(), TopAbs_SOLID)
    pieces = []
    while solids.More():
        piece = solids.Current()
        volume = _volume(piece)
        if volume <= 0:
            raise ValueError("invalid difference solid")
        pieces.append(dict(volume_mm3=volume, bounds_mm=_bounds(piece)))
        solids.Next()
    total = math.fsum(p["volume_mm3"] for p in pieces)
    if abs(total-expected) > epsilon:
        raise ValueError("difference and intersection disagree")
    return dict(volume_mm3=total, pieces=pieces)


def _probe(solid, axes, spans):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    if set(spans) != {a.group for a in axes}:
        raise ValueError("probe spans must cover exactly the occupied axis groups")
    low, high = _bounds(solid)
    rows = []
    for axis in axes:
        start, end = spans[axis.group]
        if not (-1e6 <= start < end <= 1e6 and min(end, high[2])-max(start, low[2]) > 1e-6):
            raise ValueError("invalid probe span or no axial overlap")
        origin = gp_Ax2(gp_Pnt(*axis.xy_mm, start), gp_Dir(0, 0, 1))
        cylinder = BRepPrimAPI_MakeCylinder(origin, axis.diameter_mm/2, end-start).Shape()
        common = _common(solid, cylinder)
        if not math.isfinite(common) or common < 0:
            raise ValueError("invalid probe intersection")
        rows.append(dict(axis=axis.id, xy_mm=axis.xy_mm, diameter_mm=axis.diameter_mm,
                         z_mm=(start, end), overlap_mm3=common))
    return dict(positive_overlap=any(row["overlap_mm3"] > 0 for row in rows), probes=rows)


def check_mount_reversal(data, request, probe_z_mm=None):
    req = MountSearch.model_validate(request)
    chosen = search_mounting_poses(req)
    result = dict(basis=req.basis, step_sha256=hashlib.sha256(data).hexdigest(),
                  status="reference_unresolved", production_release=False, physical_key_verified=False,
                  coordinate_frame="fixed_xy_moving_z", alternatives=[], reference_count=len(chosen["candidates"]))
    if not chosen["complete"] or len(chosen["candidates"]) != 1:
        return result
    ref, = chosen["candidates"]
    if ref["alternate_assignment"]:
        return result
    by_axis = {p["axis"]: p["seat"] for p in ref["pairs"]}
    # Independent records select the intended build. Remove those records, but
    # keep the very same physical axes, groups, pin diameters and finite slots.
    axes = [a for a in req.axes if a.id in by_axis]
    free = search_mounting_poses(req.model_copy(update=dict(axes=axes, required_pairs={})))
    result.update(reference=dict(ref), unrestricted_count=len(free["candidates"]))
    if not free["complete"] or len(free["candidates"]) > 9:
        return dict(result, status="search_limit")
    if any(p["alternate_assignment"] for p in free["candidates"]):
        return dict(result, status="assignment_unresolved")
    solid = _read(data)
    original = _pose(solid, ref)
    volume = _volume(original)
    if volume <= 0:
        raise ValueError("nonpositive mounting STEP volume")
    epsilon = max(1e-7, volume*1e-11)
    result.update(volume_mm3=volume, numerical_epsilon_mm3=epsilon)
    if probe_z_mm is not None:
        result["reference"]["probe_check"] = _probe(original, axes, probe_z_mm)
    found = False
    for pose in free["candidates"]:
        if pose == ref:
            found = True
            continue
        other = _pose(solid, pose)
        if probe_z_mm is not None:
            pose["probe_check"] = _probe(other, axes, probe_z_mm)
        common = _common(original, other)
        if not math.isfinite(common) or common > volume + epsilon:
            raise ValueError("invalid mounting intersection")
        changes = [dict(axis=p["axis"], before=by_axis[p["axis"]], after=p["seat"])
                   for p in pose["pairs"] if by_axis[p["axis"]] != p["seat"]]
        result["alternatives"].append(dict(
            pose=pose, turn_deg=math.remainder(pose["angle_deg"]-ref["angle_deg"], 360),
            changed_seats=changes, common_mm3=common,
            reference_only=_difference(original, other, volume-common, epsilon),
            alternative_only=_difference(other, original, volume-common, epsilon)))
    if not found:
        raise ValueError("unrestricted search lost reference pose")
    if probe_z_mm is not None and result["reference"]["probe_check"]["positive_overlap"]:
        return dict(result, status="reference_probe_overlap")
    return dict(result, status="same_axes_alternative" if result["alternatives"] else "no_alternative_found")

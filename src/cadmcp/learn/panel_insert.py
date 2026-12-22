"""Check through-wall hardware in its installed position using solid intersections."""
import hashlib
import math

from ..ir.assembly_resolve import rotate_xyz, translate
from ..jaw_fit import _area
from ..jaw_pickup import _planes
from .bench_export import _match, _measure
from .locator_walls import _items
from .paired_span import _EPS
from .span_resize import _move
from .step_pair import _bounds, _mounted, _overlap, _volume
from .translation import _gap


def _slice(hardware, axis, first, last):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt

    a, b = _bounds(hardware)
    if a[axis] > first+_EPS or b[axis] < last-_EPS:
        raise ValueError("hardware does not span the panel thickness")
    lo, hi = [x-1 for x in a], [x+1 for x in b]
    lo[axis], hi[axis] = first, last
    slab = BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape()
    op = BRepAlgoAPI_Common(hardware, slab)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("cannot isolate the through-wall profile")
    # Ignore isolated faces from the coplanar flange. Retain every volumetric piece.
    solids = list(_items(op.Shape(), TopAbs_SOLID, "Solid"))
    if not 1 <= len(solids) <= 64 or any(_volume(s) <= 0. for s in solids):
        raise ValueError("invalid or empty through-wall profile")
    if not any(abs(a[axis]-first) < _EPS and abs(b[axis]-last) < _EPS
               for a, b in map(_bounds, solids)):
        raise ValueError("no continuous through-wall member")
    return solids


def _seat(panel, hardware, axis, sign, plane, inner):
    frame = rotate_xyz(*((0, 0, 90), (0, 0, 0), (-90, 0, 0))[axis])[:3]
    plate, insert = (_mounted(obj, frame, copy=False) for obj in (panel, hardware))
    outside = list(_planes(plate, sign, plane))
    inside = list(_planes(plate, -sign, inner))
    flange = list(_planes(insert, -sign, plane))
    if not outside or not inside or len(outside)*(len(inside)+len(flange)) > 512:
        raise ValueError("cannot confirm panel faces at the supplied thickness")
    if not any(_area(face, _move(back, 1, plane-inner)) > _EPS for face in outside for back in inside):
        raise ValueError("panel faces do not overlap at the supplied thickness")
    return math.fsum(_area(a, b) for a in outside for b in flange)


def _rear_gap(rear, other):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    volume, _ = _overlap(rear, other)
    if volume:
        return dict(overlap_mm3=volume, gap_mm=0., nearest_vector_mm=None)
    d = BRepExtrema_DistShapeShape(rear, other)
    if not d.IsDone() or not d.NbSolution() or d.InnerSolution():
        raise ValueError("indeterminate rear clearance")
    a, b = d.PointOnShape1(1).Coord(), d.PointOnShape2(1).Coord()
    if not math.isfinite(d.Value()) or not math.isclose(d.Value(), math.dist(a, b), abs_tol=1e-6):
        raise ValueError("inconsistent rear distance")
    return dict(overlap_mm3=volume, gap_mm=d.Value(), nearest_vector_mm=[y-x for x, y in zip(a, b)])


def _rear_trial(site, bodies, axis, sign, inner):
    from .contact_sweep import contact_sweep

    rear = bodies[site.rear]
    motion = [0., 0., 0.]
    motion[axis] = sign * site.rear_trial.advance_mm
    fixed = {"panel": bodies[site.panel], "insert": bodies[site.insert]}
    paths = {k: contact_sweep(rear, obj, motion) for k, obj in fixed.items()}
    rows = []
    for offset in [(0., 0., 0.), *site.rear_trial.offsets_mm]:
        delta = [a+b for a, b in zip(motion, offset)]
        moved = _mounted(rear, translate(*delta)[:3])
        readings = {key: _rear_gap(moved, other) for key, other in fixed.items()}
        area = _seat(fixed["panel"], moved, axis, -sign, inner, inner+sign*site.thickness_mm)
        rows.append(dict(offset_mm=offset, seat_mm2=area, **readings))
    return dict(paths=paths, samples=rows, clamp_verified=False, tolerance_verified=False)


def _site(site, bodies):
    axis = "XYZ".index(site.axis)
    sign = 1 if site.outside == "high" else -1
    panel, hardware = bodies[site.panel], bodies[site.insert]
    plane = _bounds(panel)[int(sign > 0)][axis]
    inner = plane-sign*site.thickness_mm
    area = _seat(panel, hardware, axis, sign, plane, inner)
    pieces = _slice(hardware, axis, *sorted((plane, inner)))
    volume, region = _overlap(panel, hardware)
    gap = min(_gap(s, panel) for s in pieces)
    if volume > 0:
        gap = 0.
    net = gap-site.loss_mm
    issues = []
    if volume > 0:
        issues.append("solid_interference")
    if net <= site.clearance_mm+_EPS:
        issues.append("insufficient_clearance")
    if area <= _EPS:
        issues.append("no_planar_seat")
    elif site.min_seat_mm2 is None:
        issues.append("seat_requirement_missing")
    elif area < site.min_seat_mm2:
        issues.append("insufficient_seat")
    rear = None
    if site.rear is not None:
        part = bodies[site.rear]
        rear = dict(signed_extreme_to_inner_mm=sign*(inner-_bounds(part)[int(sign > 0)][axis]))
        for key, other in (("panel", panel), ("insert", hardware)):
            rear[key] = _rear_gap(part, other)
            if rear[key]["overlap_mm3"] > 0:
                issues.append(f"rear_{key}_interference")
            elif rear[key]["gap_mm"] > _EPS:
                issues.append(f"rear_{key}_separated")
    trial = None
    if site.rear_trial:
        trial = _rear_trial(site, bodies, axis, sign, inner)
        if any(p["status"] not in ("no_nominal_overlap", "box_separated") for p in trial["paths"].values()):
            issues.append("rear_path_not_clear")
        if any(s["seat_mm2"] <= _EPS for s in trial["samples"]):
            issues.append("rear_trial_unseated")
        if any(s[k]["overlap_mm3"] > 0 for s in trial["samples"] for k in ("panel", "insert")):
            issues.append("rear_trial_interference")
    return dict(**site.model_dump(mode="json"), outside_plane_mm=plane, inside_plane_mm=inner,
                wall_pieces=len(pieces), wall_bounds_mm=[_bounds(s) for s in pieces],
                overlap_mm3=volume, overlap_bounds_mm=_bounds(region) if volume else None,
                wall_gap_mm=gap, net_gap_mm=net, seat_area_mm2=area, rear_measurements=rear,
                trial=trial, issues=issues, clamp_verified=False)


def inspect(request, data):
    if hashlib.sha256(data).hexdigest() != request.scene.sha256:
        raise ValueError("scene digest changed")
    solids = []
    _measure(len(request.bounds_mm), data, _capture=solids, max_count=48)
    indices = _match(solids, [a+b for a, b in request.bounds_mm.values()])
    src = {k: solids[i] for k, i in zip(request.bounds_mm, indices, strict=True)}
    results = []
    for site in request.sites:
        try:
            results.append(_site(site, src))
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise ValueError(f"{site.panel} / {site.insert}: {exc}") from exc
    return dict(basis=request.basis, scene_sha256=request.scene.sha256, sites=results,
                status="hold" if any(r["issues"] for r in results) else "geometry_only",
                installation_verified=False, production_release=False)

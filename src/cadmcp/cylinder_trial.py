"""Recognise and register a coaxial piston, rod and separate seating nut."""
from decimal import Decimal
import math

from pydantic import Field

from .cylinder_poses import CylinderBodies, CylinderPoses, plan_cylinder_poses
from .guide_screw_check import RouteExport
from .guided_axis import GuidedAxis
from .ir.common import Strict
from .learn.step_pair import _bounds
from .traverse_trial import EPS, _walls


class CylinderTrial(Strict):
    source: RouteExport
    body_count: int = Field(ge=3, le=32)
    drive: GuidedAxis
    offset_mm: float = Field(allow_inf_nan=False)
    trial_projection_mm: float | None = Field(default=None, gt=0, le=1e4, allow_inf_nan=False)


def recognize(drive, solids):
    """Use complete cylindrical walls only. Do not use a STEP enumeration as a native identity."""
    boxes = [_bounds(s) for s in solids]
    possible = []
    for axis in range(3):
        def walls(solid, inner):
            return [(d, a, b) for u, v, d, a, b in _walls(solid, axis, inner=inner)
                    if math.hypot(u, v) < EPS]

        inside = [walls(s, True) for s in solids]
        outside = [walls(s, False) for s in solids]
        for housing, bores in enumerate(inside):
            for chamber, start, end in bores:
                for rod, rims in enumerate(outside):
                    if rod == housing:
                        continue
                    for piston, a, b in rims:
                        if (piston >= chamber or abs((end-start)-(b-a)-drive.stroke_mm) > EPS):
                            continue
                        for sign in (-1, 1):
                            forward = int(sign > 0)
                            back = 1-forward
                            if abs((a, b)[back]-(start, end)[back]) > EPS:
                                continue
                            if not any(d < piston and abs((lo, hi)[back]-(start, end)[forward]) < EPS
                                       for d, lo, hi in bores):
                                continue
                            tip = boxes[rod][forward][axis]
                            if (abs(boxes[rod][back][axis]-(a, b)[back]) > EPS or
                                    any(sign*(box[forward][axis]-tip) >= -EPS for i, box in enumerate(boxes)
                                        if i != rod)):
                                continue
                            for nut, holes in enumerate(inside):
                                face = boxes[nut][forward][axis]
                                if (nut in (housing, rod) or abs(sign*(tip-face)-drive.projection_mm) > EPS
                                        or sign*(boxes[nut][back][axis]-boxes[housing][forward][axis]) <= EPS
                                        or not any(d < piston for d, _, _ in holes)):
                                    continue
                                possible.append(dict(axis=axis, sign=sign, housing=housing, rod=rod, nut=nut,
                                                     chamber_mm=end-start, piston_mm=b-a, piston_diameter_mm=piston,
                                                     chamber_diameter_mm=chamber, stroke_mm=end-start-(b-a),
                                                     tip_mm=tip, face_mm=face))
    if len(possible) != 1:
        raise ValueError("require a unique coaxial retracted piston, stroke and seating nut")
    return possible[0]


def signature(solid):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, props, 1e-9)
    lo, hi = _bounds(solid)
    volume, center = props.Mass(), props.CentreOfMass().Coord()
    BRepGProp.SurfaceProperties_s(solid, props, 1e-9)
    return dict(box_mm=[*lo, *hi], center_mm=list(center), volume_mm3=volume, area_mm2=props.Mass())


def match_bodies(solids, measured, moving=(), vector=(0., 0., 0.), *, native=False, shifts=None):
    """Match native or reopened STEP measurements independently of body ordering."""
    remaining = list(range(len(measured)))
    order = []
    for i, solid in enumerate(solids):
        row = signature(solid)
        delta = list((shifts or {}).get(i, vector if i in moving else [0.]*3))
        box = [x+y for x, y in zip(row["box_mm"], delta*2, strict=True)]
        center = [x+y for x, y in zip(row["center_mm"], delta, strict=True)]
        matches = []
        for j in remaining:
            candidate = measured[j]
            # SW integrates first moments independently on curved surfaces.
            # Use per-axis tolerance only for native name lookup, never for STEP.
            centroid_ok = (all(abs(a-b) <= .0001 for a, b in zip(center, candidate["center_mm"], strict=True))
                           if native else math.dist(center, candidate["center_mm"]) <= .0001)
            if (all(math.isclose(row[k], candidate[k], abs_tol=.002, rel_tol=1e-4 if native else 2e-6)
                    for k in ("volume_mm3", "area_mm2")) and
                    math.dist(box, candidate["box_mm"]) <= EPS and
                    centroid_ok):
                matches.append(j)
        if len(matches) != 1:
            raise ValueError(f"cannot match cylinder body {i} to one measured solid")
        order.append(matches[0])
        remaining.remove(matches[0])
    if remaining:
        raise ValueError("unexpected extra cylinder bodies")
    return order


def cylinder_request(trial, solids, native):
    drive, source = trial.drive, trial.source
    group = recognize(drive, solids)
    order = match_bodies(solids, native, native=True)
    names = [native[j]["name"] for j in order]
    aligned = group["sign"] == (1 if drive.extends_toward == "+" else -1)
    tip = Decimal(str(round(group["tip_mm"], 6)))
    face = tip-group["sign"]*Decimal(str(drive.projection_mm))
    origin = Decimal(str(drive.retracted_tip_mm)) - (tip if aligned else -tip)
    bodies = CylinderBodies(basis=drive.basis, configuration=source.configuration, source_sha256=source.native_sha256,
                            local_axis="XYZ"[group["axis"]], alignment="+" if aligned else "-", origin_mm=float(origin),
                            rod=names[group["rod"]], locknut=names[group["nut"]],
                            fixed=[name for i, name in enumerate(names) if i not in (group["rod"], group["nut"])],
                            tip_mm=float(tip), locknut_face_mm=float(face))
    offsets = drive.required_offsets_mm
    if not offsets or not offsets[0] <= trial.offset_mm <= offsets[1]:
        raise ValueError("inspection offset must be inside the requested working range")
    req = CylinderPoses(drive=drive, bodies=bodies, offsets_mm=sorted(set([*offsets, trial.offset_mm])),
                        trial_projection_mm=trial.trial_projection_mm)
    plan = plan_cylinder_poses(req)
    if not plan["poses"] or not any(p["offset_mm"] == trial.offset_mm and p["extension_mm"] > 0
                                    for p in plan["poses"]):
        raise ValueError("require a feasible, extended working pose")
    return req, group

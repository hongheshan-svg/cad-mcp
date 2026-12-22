"""Reconcile a radial port, a seated chamfered stem and an exact solid overlap.

The profiles describe the saved *smooth* geometry, not actual threads. A trial
rotates the cylinder only, about a declared local axis through its origin.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .axial_overlap import compare_axial_overlaps
from .ir.assembly_resolve import apply, euler_xyz, invert_rigid, matmul, rotate_xyz
from .stepped_joint import _dot, _numbers, _rigid_matrix, _unit

_EPS = 1e-5  # geometric reconstruction in mm, not a fit tolerance
_Positive = Annotated[float, Field(gt=0)]
_Point = Annotated[list[float], Field(min_length=3, max_length=3)]


class PortSite(BaseModel):
    """Independent nominal geometry in the respective part frames, in mm."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")

    body: str
    fitting: str
    basis: str
    entry_mm: _Point
    inward: _Point
    bore_mm: _Positive
    depth_mm: _Positive
    land_mm: _Positive
    seat_mm: _Point
    stem_axis: _Point
    shoulder_mm: _Positive
    stem_mm: _Positive
    reach_mm: _Positive
    tip_mm: _Positive
    bevel_length_mm: _Positive
    roll_axis: Literal["x", "y", "z"] | None = None

    @model_validator(mode="after")
    def geometry(self):
        if (self.body.casefold() == self.fitting.casefold()
                or any(not s or s.strip() != s for s in (self.body, self.fitting, self.basis))):
            raise ValueError("expected distinct instances and a traceable profile source")
        _unit(self.inward)
        _unit(self.stem_axis)
        if not (self.tip_mm < self.stem_mm < self.shoulder_mm <= self.land_mm
                and self.bore_mm < self.stem_mm and self.bevel_length_mm < self.reach_mm < self.depth_mm):
            raise ValueError("expected a chamfered stem, overlapping smooth profiles and a flat seat")
        if self.roll_axis and abs(self.inward["xyz".index(self.roll_axis)]) > 1e-8:
            raise ValueError("roll correction requires a radial port")
        return self


def _along(p, u, length):
    return [x + length * v for x, v in zip(p, u, strict=True)]


def _rotate(matrix, axis):
    return [_dot(row[:3], axis) for row in matrix[:3]]


def _radius_match(face, radius):
    return abs(_numbers([face["radius_mm"]], 1)[0] - radius) <= _EPS


def _band(face, start, axis, length, r, end_r):
    if r == end_r and (face.get("closed") is not True or not _radius_match(face, r)
                       or abs(abs(_dot(_unit(face["axis"]), axis))-1) > 1e-9):
        return False
    rims = face["circular_rims"]
    if len(rims) != 2:
        return False
    area = math.pi * (r+end_r) * math.hypot(length, r-end_r)
    if not math.isclose(_numbers([face["area_mm2"]], 1)[0], area, rel_tol=1e-6):
        return False
    ends = [(start, r), (_along(start, axis, length), end_r)]
    return any(all(math.dist(_numbers(rim["center_mm"], 3), point) <= _EPS
                   and abs(abs(_dot(_unit(rim["axis"]), axis))-1) <= 1e-9 and _radius_match(rim, radius)
                   for rim, (point, radius) in zip(order, ends)) for order in (rims, rims[::-1]))


def _ring(face, center, outward, inner, outer):
    a, b, area = _numbers([face["inner_diameter_mm"], face["outer_diameter_mm"], face["area_mm2"]], 3)
    return (math.dist(_numbers(face["center_mm"], 3), center) <= _EPS
            and math.dist(_unit(face["normal"]), outward) <= 1e-7
            and max(abs(inner-a), abs(outer-b)) <= _EPS
            and math.isclose(area, math.pi * (outer**2-inner**2) / 4, rel_tol=1e-6))


def _faces(s, body, fitting):
    shank = s.reach_mm - s.bevel_length_mm
    bevel = _along(s.seat_mm, s.stem_axis, shank)
    return {
        "bore": [i for i, f in enumerate(body["cylinders"])
                 if _band(f, s.entry_mm, s.inward, s.depth_mm, s.bore_mm/2, s.bore_mm/2)],
        "land": [i for i, f in enumerate(body["annuli"])
                 if _ring(f, s.entry_mm, [-v for v in s.inward], s.bore_mm, s.land_mm)],
        "shoulder": [i for i, f in enumerate(fitting["annuli"])
                     if _ring(f, s.seat_mm, s.stem_axis, s.stem_mm, s.shoulder_mm)],
        "stem": [i for i, f in enumerate(fitting["outer_cylinders"])
                 if _band(f, s.seat_mm, s.stem_axis, shank, s.stem_mm/2, s.stem_mm/2)],
        "bevel": [i for i, f in enumerate(fitting["outer_cones"])
                  if _band(f, bevel, s.stem_axis, s.bevel_length_mm, s.stem_mm/2, s.tip_mm/2)],
    }


def _errors(s, pose, target):
    entry = apply(pose, s.entry_mm)
    center = apply(target, s.seat_mm)
    axis = _rotate(pose, s.inward)
    stem = _rotate(target, s.stem_axis)
    gap = math.dist(entry, center)
    delta = math.dist(axis, stem)
    return dict(entry_mm=entry, seat_mm=center, separation_mm=gap,
                angle_deg=math.degrees(2 * math.asin(min(1., delta/2))),
                aligned=gap <= _EPS and delta <= 1e-7)


def _trial(sites, parts):
    first = sites[0]
    if len(sites) < 2 or not first.roll_axis or any(s.roll_axis != first.roll_axis for s in sites):
        return None
    i = "xyz".index(first.roll_axis)
    j, k = (i+1) % 3, (i+2) % 3
    pose = parts[first.body]["transform_mm"]
    angle = None
    for site in sites:
        local = matmul(invert_rigid(pose), parts[site.fitting]["transform_mm"])
        v, u = _rotate(local, site.stem_axis), site.inward
        if abs(v[i]) > 1e-7:
            return None
        turn = math.atan2(u[j]*v[k] - u[k]*v[j], _dot(u, v))
        if angle is not None and abs(math.remainder(turn-angle, math.tau)) > 1e-7:
            return None
        angle = turn
    rotation = [0., 0., 0.]
    rotation[i] = math.degrees(angle)
    candidate = matmul(pose, rotate_xyz(*rotation))
    angles = euler_xyz(candidate)
    # Check the actual serialized Euler rotation, including at a singularity.
    restored = rotate_xyz(*angles)
    for row, old in zip(restored[:3], candidate[:3]):
        row[3] = old[3]
    if any(not _errors(s, restored, parts[s.fitting]["transform_mm"])["aligned"] for s in sites):
        return None
    return dict(body=first.body, local_axis=first.roll_axis, roll_deg=rotation[i],
                rotate_deg=angles, offset_mm=apply(pose, [0., 0., 0.]),
                fittings=[s.fitting for s in sites], requires_native_recheck=True)


def review_ports(required, parts, interference):
    """Only conclude compatibility with the declared model of the interference."""
    sites = [PortSite.model_validate(item) for item in required]
    if not sites or len({s.fitting for s in sites}) != len(sites):
        raise ValueError("expected one requirement for each distinct fitting")
    bodies = {s.body for s in sites}
    if bodies & {s.fitting for s in sites}:
        raise ValueError("an occurrence cannot be both body and fitting")
    ids = bodies | {s.fitting for s in sites}
    instances = [parts[key]["instance"] for key in ids]
    if (any(not isinstance(x, str) or not x.strip() for x in instances)
            or len({x.casefold() for x in instances}) != len(ids)):
        raise ValueError("native occurrences are not unique")
    for key in ids:
        # Use the common proper-rigid transform validation before projection.
        _rigid_matrix(parts[key]["transform_mm"])
    rows, joints = [], []
    groups, used = defaultdict(list), set()
    for s in sites:
        body, fitting = parts[s.body], parts[s.fitting]
        faces = _faces(s, body, fitting)
        for tag in ("bore", "land"):
            for face in faces[tag]:
                if (s.body, tag, face) in used:
                    raise ValueError("duplicate port in the independent schedule")
                used.add((s.body, tag, face))
        pose = body["transform_mm"]
        errors = _errors(s, pose, fitting["transform_mm"])
        issues = [key + "_not_unique" for key, hits in faces.items() if len(hits) != 1]
        if not errors["aligned"]:
            issues.append("pose_mismatch")
        groups[s.body].append((s, len(rows)))
        rows.append(dict(required=s.model_dump(mode="json"), faces=faces, **errors, issues=issues))
        # Predict the correctly seated case even for a misplaced occurrence.
        joints.append(dict(outer=fitting["instance"], bore=body["instance"], basis=s.basis,
                           origin_mm=list(errors["entry_mm"]), axis=_rotate(pose, s.inward),
                           outer_profile_mm=[[0., s.stem_mm/2], [s.reach_mm-s.bevel_length_mm, s.stem_mm/2],
                                             [s.reach_mm, s.tip_mm/2]],
                           bore_profile_mm=[[0., s.bore_mm/2], [s.depth_mm, s.bore_mm/2]]))
    comparison = compare_axial_overlaps(interference, joints)
    for row, result in zip(rows, comparison["comparisons"], strict=True):
        if not result["matched"]:
            row["issues"].append("overlap_" + result["reason"])
        row["seated_comparison"] = result
    trials = []
    for group in groups.values():
        if (any(not rows[i]["aligned"] for _, i in group)
                and all(all(len(hits) == 1 for hits in rows[i]["faces"].values()) for _, i in group)):
            trial = _trial([s for s, _ in group], parts)
            if trial:
                trials.append(trial)
    explained = {i for row in rows if not row["issues"] for i in row["seated_comparison"]["indices"]}
    return dict(status="hold", production_release=False, consistent=len(explained), total=len(sites),
                rows=rows, trials=trials, interference_count=interference["count"],
                unexplained_indices=sorted(set(range(interference["count"])) - explained))

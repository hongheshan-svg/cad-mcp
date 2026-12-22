"""Rotation of an installed shoulder around a specified normal to its bearing plane."""
from __future__ import annotations

import hashlib
import math

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..ir.assembly_resolve import rotate_xyz
from ..ir.common import Strict
from ..jaw_fit import _area
from ..jaw_pickup import _planes
from ..slot_layout import Allowance, Length, Position
from .body_motion import _match
from .channel_guide_fit import EPS, _slice, angular_gap
from .step_leaf import _measure
from .step_pair import _bounds, _common, _mounted, _volume
from .step_shoulders import _millimetre_binding, _parse
from .translation import _distance

Point = tuple[Position, Position, Position]


class SeatedRotation(Strict):
    basis: Label
    sha256: Digest
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=2, max_length=64)
    seat: Label
    shaft: Label
    attachments: list[Label] = Field(default_factory=list, max_length=3)
    neighbors: list[Label] = Field(default_factory=list, max_length=8)
    shoulder_mm: Point = Field(description="贴合面与转轴交点，装配坐标 mm")
    axis: Point = Field(description="沿导向段指向肩部的单位向量")
    half_angle_deg: float = Field(gt=0., le=180., strict=True)
    required_gap_mm: Length
    loss_mm: Allowance
    budget: int = Field(default=63, strict=True, ge=1, le=255)

    @model_validator(mode="after")
    def check(self):
        selected = [self.shaft, self.seat, *self.attachments, *self.neighbors]
        if len(set(selected)) != len(selected) or not set(selected) <= self.bounds_mm.keys():
            raise ValueError("select distinct registered solids")
        if abs(math.hypot(*self.axis)-1) > 1e-9:
            raise ValueError("expected a unit rotation axis")
        if any(x >= y for lo, hi in self.bounds_mm.values() for x, y in zip(lo, hi)):
            raise ValueError("expected strictly increasing bounds")
        if (2+len(self.attachments)+(1+len(self.attachments))*len(self.neighbors))*(self.budget+3) > 3200:
            raise ValueError("rotation check budget too large")
        return self


def _frame(q):
    # Project onto an orthonormal frame with the shoulder plane at local Z=0.
    def cross(a, b):
        return [a[i-2]*b[i-1]-a[i-1]*b[i-2] for i in range(3)]

    def unit(v):
        return [k/math.hypot(*v) for k in v]

    z = unit(q.axis)
    ref = min(range(3), key=lambda i: abs(z[i]))
    x = unit(cross([int(i == ref) for i in range(3)], z))
    y = cross(z, x)
    return [row + [-math.fsum(a*b for a, b in zip(row, q.shoulder_mm))] for row in (x, y, z)]


def _split(part):
    low, high = _bounds(part)
    if not low[2] < -EPS or not high[2] > EPS:
        raise ValueError("each member must straddle the bearing plane")
    below = _slice(part, low[2]-1, 0.)
    above = _slice(part, 0., high[2]+1)
    total = _volume(part)
    residual = abs(total-_volume(below)-_volume(above))
    # Re-integrating trimmed curved faces can change the last digits of the volume.
    # This consistency check does not alter the two solids or the gap criterion.
    if residual > max(1e-5, total*1e-7):
        raise ValueError("bearing split changed total solid volume")
    return below, above, residual


def _bearing_area(seat, shaft):
    # The common plane must be present on the uncut parts, not merely a cut face.
    frame = rotate_xyz(-90., 0., 0.)[:3]
    floor = list(_planes(_mounted(seat, frame), 1, 0.))
    shoulder = list(_planes(_mounted(shaft, frame), -1, 0.))
    area = math.fsum(_area(a, b) for a in floor for b in shoulder)
    if area <= EPS:
        raise ValueError("no common nominal shoulder bearing face")
    return area


def _arc(q, moving, fixed):
    bounds = _bounds(moving)
    radius = math.hypot(*(max(abs(bounds[0][i]), abs(bounds[1][i])) for i in (0, 1)))
    samples = {}

    def sample(angle):
        if angle not in samples:
            shape = _mounted(moving, rotate_xyz(0., 0., angle)[:3], copy=False) if angle else moving
            gap, volume = _distance(shape, fixed, (0., 0., 0.))
            samples[angle] = dict(angle_deg=angle, gap_mm=0. if volume else gap, overlap_mm3=volume)
        return samples[angle]

    checks = [sample(v) for v in (0., -q.half_angle_deg, q.half_angle_deg)]
    worst = min(checks, key=lambda r: (r["gap_mm"], -r["overlap_mm3"]))
    if worst["gap_mm"]-q.loss_mm < q.required_gap_mm:
        report = dict(status="insufficient", witness_deg=worst["angle_deg"], witness_mm=worst["gap_mm"])
    else:
        report = angular_gap(q.half_angle_deg, radius, q.loss_mm, q.required_gap_mm,
                             lambda deg: sample(deg)["gap_mm"], budget=q.budget, refine=False)
    if report["status"] == "insufficient":
        report["witness"] = sample(report["witness_deg"])
    report.update(poses=checks, evaluated=len(samples))
    return report


def check_seated_rotation(q, solids):
    q = SeatedRotation.model_validate(q)
    if solids.keys() != q.bounds_mm.keys():
        raise ValueError("body inventory mismatch")
    frame = _frame(q)
    moving, fixed = [q.shaft, *q.attachments], [q.seat, *q.neighbors]
    local = {k: _mounted(solids[k], frame) for k in moving + fixed}
    seat, shaft = local[q.seat], local[q.shaft]
    initial = _common(seat, shaft)
    result = dict(status="hold", inputs=q.model_dump(mode="json"), production_release=False,
                  motion_authorized=False, initial_overlap_mm3=initial,
                  ignored=sorted(solids.keys()-local.keys()), checks=[],
                  pending=["registration", "axial_and_tilt_limits", "bearing_under_load", "assembly_sequence",
                           "unspecified_neighbors", "attached_lines"])
    if initial:
        return dict(result, sweep="initial_overlap")
    result["nominal_contact_mm2"] = _bearing_area(seat, shaft)
    pilot, _, shaft_error = _split(shaft)
    _, upper, seat_error = _split(seat)
    result["split_residual_mm3"] = {q.shaft: shaft_error, q.seat: seat_error}

    def add(a, b, region, moving_part, fixed_part):
        result["checks"].append(dict(moving=a, fixed=b, region=region, **_arc(q, moving_part, fixed_part)))

    # The omitted cross pair lies in opposite closed half-spaces at every angle.
    # Only the intentional axial contact can occur there. Never skip the entire host.
    add(q.shaft, q.seat, "pilot", pilot, seat)
    add(q.shaft, q.seat, "shoulder", shaft, upper)
    for a in moving:
        for b in fixed:
            if (a, b) != (q.shaft, q.seat):
                add(a, b, "whole", local[a], local[b])
    states = {c["status"] for c in result["checks"]}
    result["sweep"] = next(k for k in ("insufficient", "unresolved", "clear") if k in states)
    return result


def inspect_seated_rotation(data, request):
    q = SeatedRotation.model_validate(request)
    if hashlib.sha256(data).hexdigest() != q.sha256:
        raise ValueError("assembly STEP hash mismatch")
    rows, solid_ids = _parse(data)
    try:
        bound = set()
        for key, (kind, refs, _) in rows.items():
            if kind in (b"SHAPE_REPRESENTATION", b"ADVANCED_BREP_SHAPE_REPRESENTATION"):
                _millimetre_binding(rows, [(key, refs[-1])])
                bound.update(refs[:-1])
        if not solid_ids or not set(solid_ids) <= bound:
            raise ValueError("unbound STEP solids")
    except (KeyError, IndexError, ArithmeticError) as exc:
        raise ValueError("invalid STEP units") from exc
    solids = []
    _measure(len(q.bounds_mm), data, _capture=solids)
    ids = _match(solids, [lo+hi for lo, hi in q.bounds_mm.values()])
    return check_seated_rotation(q, {k: solids[i] for k, i in zip(q.bounds_mm, ids, strict=True)})

"""Axial positions of bodies inside a purchased, retracted cylinder.

Use a common datum for the drive and the mating face. A pose is an inspection
sample, not a separate item for purchasing or proof of continuous motion.
"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .drawing_scope import spec_digest
from .guided_axis import GuidedAxis, plan_guided_axis
from .ir.assembly_resolve import apply
from .stepped_joint import _rigid_matrix, _unit

_Length = Annotated[float, Field(ge=-1e9, le=1e9)]
_Name = Annotated[str, Field(pattern=r"\S")]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")


class CylinderBodies(_Input):
    """Local positive axis may be parallel or antiparallel to the world axis."""
    basis: _Name
    source_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    configuration: _Name
    local_axis: Literal["X", "Y", "Z"]
    alignment: Literal["+", "-"]
    origin_mm: _Length
    rod: _Name
    locknut: _Name
    fixed: list[_Name] = Field(min_length=1)
    # Two planes independently measured on the retracted source.
    tip_mm: _Length
    locknut_face_mm: _Length

    @model_validator(mode="after")
    def unique(self):
        names = [self.rod, self.locknut, *self.fixed]
        if len({s.strip().casefold() for s in names}) != len(names):
            raise ValueError("each solid body needs a unique identity")
        return self


class CylinderPoses(_Input):
    drive: GuidedAxis
    bodies: CylinderBodies
    offsets_mm: list[_Length] = Field(min_length=2)
    trial_projection_mm: float | None = Field(default=None, gt=0, le=1e4)

    @model_validator(mode="after")
    def span(self):
        points = self.offsets_mm
        if len(set(points)) != len(points) or self.drive.required_offsets_mm != [min(points), max(points)]:
            raise ValueError("provide distinct inspection positions including both required limits")
        return self


def _mm(x):
    return Fraction(str(x))


def plan_cylinder_poses(request: CylinderPoses | dict) -> dict:
    """Compute local translations for a retracted rod and its seating locknut."""
    req = CylinderPoses.model_validate(request)
    drive, bodies = req.drive, req.bodies
    sign = 1 if drive.extends_toward == "+" else -1
    align = 1 if bodies.alignment == "+" else -1
    base = _mm(bodies.origin_mm)
    tip = base + align * _mm(bodies.tip_mm)
    nut = base + align * _mm(bodies.locknut_face_mm)
    if tip != _mm(drive.retracted_tip_mm):
        raise ValueError("retracted rod tip differs from the drive datum")
    if sign * (tip - nut) != _mm(drive.projection_mm) or tip == nut:
        raise ValueError("rod projection differs from the locknut seat")
    # Keep the measured retracted rod/nut relationship as the source datum.
    # At each working face the nut retains its seat, only the piston stroke changes.
    target = req.trial_projection_mm
    axis = plan_guided_axis(drive if target is None else drive.model_copy(update={"projection_mm": target}))
    request_data = req.model_dump(mode="json", exclude={"trial_projection_mm"} if target is None else set())
    report = dict(request=request_data, request_sha256=spec_digest(request_data),
                  status="hold", production_release=False, axis=axis, poses=[], issues=list(axis["issues"]))
    if report["issues"]:
        return report
    for t in req.offsets_mm:
        face = _mm(drive.mating_face_mm) + _mm(t)
        seat_delta = face - nut
        delta = seat_delta if target is None else face + sign*_mm(target) - tip
        extension = sign * delta
        if not 0 <= extension <= _mm(drive.stroke_mm):
            raise ValueError("inspection position exceeds stroke")
        xyz = [0., 0., 0.]
        xyz["XYZ".index(bodies.local_axis)] = float(align * delta)
        report["poses"].append(dict(offset_mm=t, extension_mm=float(extension), translation_mm=xyz,
                                    world_tip_mm=float(tip+delta), world_locknut_face_mm=float(face),
                                    end_reserves_mm=[float(extension), float(_mm(drive.stroke_mm)-extension)]))
        if target is not None:
            seat = [0., 0., 0.]
            seat["XYZ".index(bodies.local_axis)] = float(align * seat_delta)
            report["poses"][-1].update(locknut_translation_mm=seat, trial_projection_mm=target)
    if any(0 in p["end_reserves_mm"] for p in report["poses"]):
        report["issues"].append("no_drive_end_reserve")
    return report


_Point = Annotated[list[_Length], Field(min_length=3, max_length=3)]


class CylinderDatum(_Input):
    """Independent joint face and opening axis in joint-local coordinates."""
    basis: _Name
    face_mm: _Point
    outward: _Point


class CylinderSample(_Input):
    """Use the saved occurrences, with rod and locknut planes read from the posed part."""
    offset_mm: _Length
    cylinder_transform_mm: list[list[_Length]]
    joint_transform_mm: list[list[_Length]]
    tip_mm: _Length
    locknut_face_mm: _Length


def check_cylinder_poses(request: CylinderPoses, joint: CylinderDatum, samples: list[CylinderSample]) -> dict:
    """Compare axial geometry, including lateral alignment, at every requested pose.

    The cylinder centerline must pass through its local origin. Input face
    positions are measurements, never substituted with planned translations.
    """
    req = CylinderPoses.model_validate(request)
    plan = plan_cylinder_poses(req)
    if not plan["poses"]:
        raise ValueError("cannot inspect an infeasible motion")
    datum = CylinderDatum.model_validate(joint)
    normal = _unit(datum.outward)
    rows = [CylinderSample.model_validate(s) for s in samples]
    by_offset = {s.offset_mm: s for s in rows}
    if len(by_offset) != len(rows) or by_offset.keys() != set(req.offsets_mm):
        raise ValueError("supply each inspection position exactly once")
    i = "XYZ".index(req.drive.axis)
    j = "XYZ".index(req.bodies.local_axis)
    sign = 1 if req.drive.extends_toward == "+" else -1
    alignment = 1 if req.bodies.alignment == "+" else -1
    expected = [1 if n == i else 0 for n in range(3)]
    result = []
    reference = _rigid_matrix(by_offset[min(by_offset)].cylinder_transform_mm)
    for pose in plan["poses"]:
        row = by_offset[pose["offset_mm"]]
        cyl = _rigid_matrix(row.cylinder_transform_mm)
        mate = _rigid_matrix(row.joint_transform_mm)
        face = apply(mate, tuple(datum.face_mm))
        direction = [sum(a*b for a, b in zip(r[:3], normal)) for r in mate[:3]]
        seat = [r[3]+row.locknut_face_mm*r[j] for r in cyl[:3]]
        tip = [r[3]+row.tip_mm*r[j] for r in cyl[:3]]
        axial_gap = sign*(face[i]-seat[i])
        projected = sign*(tip[i]-face[i])
        eccentricity = math.hypot(*(a-b for n, (a, b) in enumerate(zip(face, seat)) if n != i))
        issues = []
        if (abs(cyl[i][3]-req.bodies.origin_mm) > 1e-5
                or any(math.dist(a[:3], b[:3]) > 1e-8 or abs(a[3]-b[3]) > 1e-5
                       for a, b in zip(reference, cyl))):
            issues.append("cylinder_base_moved")
        if math.dist([alignment*r[j] for r in cyl[:3]], expected) > 1e-8:
            issues.append("cylinder_axis")
        if math.dist([-sign*x for x in direction], expected) > 1e-8:
            issues.append("joint_axis")
        if abs(face[i]-pose["world_locknut_face_mm"]) > 1e-5:
            issues.append("joint_position")
        if eccentricity > 1e-5:
            issues.append("off_axis")
        if abs(axial_gap) > 1e-5:
            issues.append("locknut_seat")
        if abs(projected-(req.trial_projection_mm or req.drive.projection_mm)) > 1e-5:
            issues.append("rod_projection")
        result.append(dict(offset_mm=row.offset_mm, joint_face_mm=list(face), rod_tip_mm=tip,
                           locknut_face_mm=seat, seat_gap_mm=axial_gap, eccentricity_mm=eccentricity,
                           projection_mm=projected, issues=issues))
    return dict(status="hold", production_release=False, request_sha256=plan["request_sha256"],
                issues=plan["issues"], joint=datum.model_dump(mode="json"),
                matched=sum(not r["issues"] for r in result), total=len(result), samples=result)

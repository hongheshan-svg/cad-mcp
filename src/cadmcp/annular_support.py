"""Necessary flat-contact conditions for an undeformed annular lip, in millimetres."""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Annotated

from pydantic import ConfigDict, Field, model_validator

from .drawing_delivery import Label
from .drawing_scope import spec_digest
from .ir.common import Strict

_Coord = Annotated[float, Field(strict=True, ge=-1e6, le=1e6)]
_Length = Annotated[float, Field(strict=True, gt=0, le=1e6)]
_Point = Annotated[list[_Coord], Field(min_length=2, max_length=2)]


class _Input(Strict):
    model_config = ConfigDict(revalidate_instances="always", allow_inf_nan=False)


class RecessPath(_Input):
    """Samples known to belong to one connected path strictly below the contact plane."""
    basis: Label
    points_mm: list[_Point] = Field(min_length=2)
    depth_mm: _Length


class LipContact(_Input):
    basis: Label
    center_mm: _Point
    inner_radius_mm: _Length
    outer_radius_mm: _Length
    strip_y_mm: _Point
    recesses: list[RecessPath] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_ranges(self):
        if self.inner_radius_mm >= self.outer_radius_mm or self.strip_y_mm[0] >= self.strip_y_mm[1]:
            raise ValueError("expected increasing lip radii and flat strip limits")
        return self


def _mm(v):
    return Fraction(str(v))


def _cap(radius, edge):
    """Disk area beyond a line at signed distance edge from its centre."""
    if edge >= radius:
        return 0.
    if edge <= -radius:
        return math.pi*radius**2
    return radius**2*math.acos(edge/radius) - edge*math.sqrt(max(0., radius**2-edge**2))


def check_annular_support(request: LipContact | dict) -> dict:
    req = LipContact.model_validate(request)
    x, y = map(_mm, req.center_mm)
    lo, hi = map(_mm, req.strip_y_mm)
    inner, outer = _mm(req.inner_radius_mm), _mm(req.outer_radius_mm)
    # The strip is a superset of the real flat face. Do not count separate
    # features as a continuous channel, even if their radial projections meet.
    witnesses = []
    for path in req.recesses:
        r2 = [(_mm(px)-x)**2+(_mm(py)-y)**2 for px, py in path.points_mm]
        near, far = min(r2), max(r2)
        witnesses.append(dict(basis=path.basis, depth_mm=path.depth_mm,
                              witnessed_radial_span_mm=[math.sqrt(near), math.sqrt(far)],
                              crosses_lip=near < inner**2 and far > outer**2,
                              enters_lip=near < outer**2 and far > inner**2))
    sides = (y-lo, hi-y)
    margin = min(sides)-outer
    best = (hi-lo)/2-outer
    area = math.pi*float(outer-inner)*float(outer+inner)
    lost = sum(_cap(float(outer), float(d))-_cap(float(inner), float(d)) for d in sides)
    return dict(status="hold", production_release=False, request_sha256=spec_digest(req.model_dump(mode="json")),
                strip_margin_mm=float(margin), best_centered_margin_mm=float(best),
                fits_strip=margin >= 0, fits_strip_by_translation=best >= 0,
                annulus_mm2=area, flat_area_upper_bound_mm2=max(0., min(area, area-lost)),
                witnesses=witnesses, crossing_witnesses=sum(w["crosses_lip"] for w in witnesses))

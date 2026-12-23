"""Reconcile a radial port, a seated chamfered stem and an exact solid overlap.

The profiles describe the saved *smooth* geometry, not actual threads. A trial
rotates the cylinder only, about a declared local axis through its origin.
"""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import Field

from .stepped_joint import _dot, _numbers, _unit

_EPS = 1e-5  # geometric reconstruction in mm, not a fit tolerance
_Positive = Annotated[float, Field(gt=0)]
_Point = Annotated[list[float], Field(min_length=3, max_length=3)]


def _along(p, u, length):
    return [x + length * v for x, v in zip(p, u, strict=True)]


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

"""Transverse clearance of a symmetric dovetail seated at a common shoulder."""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .slot_layout import Allowance, Length, _d

Deviation = Annotated[float, Field(strict=True, ge=-1e6, le=1e6)]


class DrawingLimits(Strict):
    nominal: Length
    upper: Deviation | None = None
    lower: Deviation | None = None

    @model_validator(mode="after")
    def paired(self):
        if (self.upper is None) != (self.lower is None):
            raise ValueError("supply both signed deviations or neither")
        return self


class DovetailSide(Strict):
    basis: str = Field(min_length=1, max_length=1024)
    neck_width_mm: DrawingLimits
    depth_mm: DrawingLimits
    straight_mm: DrawingLimits | None = None
    included_deg: DrawingLimits | None = None


class DovetailFit(Strict):
    tongue: DovetailSide
    groove: DovetailSide
    offset_max_mm: Allowance | None = None
    required_side_mm: Allowance | None = None
    required_bottom_mm: Allowance | None = None


def screen_dovetail(request: DovetailFit) -> dict:
    """Use worst independent limits. Straight walls precede outward flanks on both members."""
    issues, pending = [], []
    limits = {}
    for name in ("tongue", "groove"):
        side = getattr(request, name)
        if not side.basis.strip():
            raise ValueError("identify the drawing or measurement for each member")
        for key in ("depth_mm", "neck_width_mm", "straight_mm", "included_deg"):
            value = getattr(side, key)
            tag = name + "." + key
            if value is None or value.upper is None:
                pending.append(tag)
                continue
            low = _d(value.nominal) + _d(value.lower)
            high = _d(value.nominal) + _d(value.upper)
            if low > high:
                issues.append(tag + ":reversed_limits")
            elif low <= 0 or (key == "included_deg" and float(high) >= 180):
                issues.append(tag + ":invalid_limits")
            else:
                limits[tag] = (low, high)
        straight, depth = name + ".straight_mm", name + ".depth_mm"
        if straight in limits and depth in limits and limits[straight][1] >= limits[depth][0]:
            issues.append(straight + ":no_guaranteed_flank")
            del limits[straight]

    def difference(key):
        g, t = limits.get("groove."+key), limits.get("tongue."+key)
        if g and t:
            return [float(g[0]-t[1]), float(g[1]-t[0])]
        return None

    for key in ("offset_max_mm", "required_side_mm", "required_bottom_mm"):
        if getattr(request, key) is None:
            pending.append(key)
    bottom = difference("depth_mm")
    neck = difference("neck_width_mm")
    if bottom is not None:
        if bottom[0] <= 0:
            issues.append("bottom_contact_possible")
        elif request.required_bottom_mm is not None and bottom[0] < request.required_bottom_mm:
            issues.append("bottom_reserve")
    if neck is not None and neck[0] <= 0:
        issues.append("neck_contact_possible")
    if neck and request.offset_max_mm is not None:
        gap = _d(neck[0])/2 - _d(request.offset_max_mm)
        if neck[0] > 0 and gap <= 0:
            issues.append("neck_offset_contact_possible")
        elif gap > 0 and request.required_side_mm is not None and gap < _d(request.required_side_mm):
            issues.append("neck_reserve")

    checks = []
    if len(limits) == 8 and bottom[0] >= 0 and request.offset_max_mm is not None:
        # A piecewise linear difference reaches its minimum at an end or a kink.
        # Smaller tongue straight and larger groove straight give less room.
        t, g = float(limits["tongue.straight_mm"][0]), float(limits["groove.straight_mm"][1])
        end = float(limits["tongue.depth_mm"][1])
        ts = math.tan(math.radians(float(limits["tongue.included_deg"][1])/2))
        gs = math.tan(math.radians(float(limits["groove.included_deg"][0])/2))
        for z in sorted({0., t, min(g, end), end}):
            clearance = neck[0]/2 - request.offset_max_mm + max(0., z-g)*gs - max(0., z-t)*ts
            checks.append(dict(depth_mm=z, horizontal_gap_mm=round(clearance, 9)))
        worst = min(row["horizontal_gap_mm"] for row in checks)
        if worst <= 0:
            issues.append("profile_contact_possible")
        elif request.required_side_mm is not None and worst < request.required_side_mm:
            issues.append("profile_reserve")
    return dict(status="review" if issues else "incomplete" if pending else "section_screen_passed",
                issues=issues, pending=pending, bottom_gap_mm=bottom, neck_total_gap_mm=neck,
                profile=checks, limiting_section=min(checks, key=lambda row: row["horizontal_gap_mm"], default=None),
                evidence=[request.tongue.basis, request.groove.basis], production_release=False,
                unverified=["corner_radii_and_relief", "retention", "travel_and_alignment", "loads_and_temperature"])

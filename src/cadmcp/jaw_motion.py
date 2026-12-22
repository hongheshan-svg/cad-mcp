"""Axis limits, indexed stops and relative travel of nested linear stages."""
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .guided_axis import AxisBudget, GuidedAxis, plan_guided_axis
from .ir.common import Strict
from .jaw_pickup import Coordinate, Pose
from .learn.step_pair import _bounds, _common, _mounted, _require_solid
from .learn.translation import _box_gap, check_translation
from .stepped_joint import _rigid_matrix

Axis = Literal["X", "Y", "Z"]
_ZERO = (0., 0., 0.)


class StageAxis(Strict):
    drive: GuidedAxis
    positive: Literal["+", "-"] = Field(description="气爪该轴正向对应导向轴坐标的正向或负向")
    budget: AxisBudget | None = None
    basis: Label = Field(description="取料零位、轴向映射和停位控制依据。未确认时用 unknown")
    control: Literal["unknown", "indexed", "continuous"] = "unknown"
    holds_mm: list[Coordinate] | None = Field(default=None, min_length=1, max_length=32,
        description="仅 indexed。按导向轴坐标给出相对取料位能保持的偏移量，含零位")

    @model_validator(mode="after")
    def validate_control(self):
        if self.drive.required_offsets_mm is not None:
            raise ValueError("derive required axis travel from the loaded path")
        if (self.control == "indexed") != (self.holds_mm is not None):
            raise ValueError("only indexed control requires a list of holding positions")
        if self.holds_mm and (0 not in self.holds_mm or len(set(self.holds_mm)) != len(self.holds_mm)):
            raise ValueError("provide unique holding positions including zero")
        return self


class StageMember(Strict):
    source: RouteExport
    bodies: int = Field(default=1, strict=True, ge=1, le=8)
    drive_from_member_mm: Pose
    follows: list[Axis] = Field(min_length=1, max_length=3, description="随动的气爪坐标轴")
    basis: Label

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.drive_from_member_mm)
        if len(set(self.follows)) != len(self.follows):
            raise ValueError("duplicate follower axis")
        return self


class RouteMechanism(Strict):
    axes: dict[Axis, StageAxis] = Field(min_length=1, max_length=3,
        description="按气爪坐标的轴名登记。各导向轴的零偏移须对应同一取料位")
    members: dict[Label, StageMember] = Field(default_factory=dict, max_length=12)

    @model_validator(mode="after")
    def registration(self):
        if len({axis.drive.axis for axis in self.axes.values()}) != len(self.axes):
            raise ValueError("each drive axis must map to a different stage axis")
        if any(not set(item.follows) <= self.axes.keys() for item in self.members.values()):
            raise ValueError("undeclared follower axis")
        return self


def review_axes(mechanism, points):
    """Independent, one-axis-at-a-time moves. Every waypoint is a commanded stop."""
    issues, missing, axes = [], [], {}
    for index, (p, q) in enumerate(zip(points, points[1:])):
        changed = [name for name, a, b in zip("XYZ", p, q) if a != b]
        if len(changed) > 1:
            issues.append(f"simultaneous_axes:{index}")
        issues.extend(f"unavailable_axis:{key}" for key in changed if key not in mechanism.axes)
    for key, item in mechanism.axes.items():
        sign = 1 if item.positive == "+" else -1
        offsets = [sign*p["XYZ".index(key)] for p in points]
        request = item.drive.model_copy(update={"required_offsets_mm": [min(offsets), max(offsets)]})
        result = plan_guided_axis(request, budget=item.budget)
        if item.control == "unknown":
            missing.append(f"{key}:holding_positions")
        unsupported = [i for i, v in enumerate(offsets) if item.holds_mm and v not in item.holds_mm]
        if unsupported:
            issues.append(f"{key}:unsupported_hold")
        if not item.budget:
            missing.append(f"{key}:axis_budget")
        issues.extend(f"{key}:{reason}" for reason in result["issues"])
        axes[key] = dict(offsets_mm=offsets, unsupported_waypoints=unsupported, travel=result)
    return dict(status="blocked" if issues else "unresolved" if missing else "clear",
                issues=list(dict.fromkeys(issues)), missing=missing, axes=axes)


def mount_bodies(key, value, count, pose):
    """All solids of one occurrence use the same rigid motion and local frame."""
    bodies = value if isinstance(value, list) else [value]
    if len(bodies) != count:
        raise ValueError("incomplete route occurrence")
    for i, body in enumerate(bodies):
        name = key if count == 1 else f"{key}[{i}]"
        yield name, _mounted(_require_solid(body), pose[:3])


def prepare_groups(mechanism, moving, fixed, members):
    """Keep stationary and moving bodies separate. Touch within a rigid group is allowed."""
    if set(members or {}) != set(mechanism.members):
        raise ValueError("require all registered moving members")
    head = "".join(sorted(mechanism.axes))
    groups = {head: dict(moving), "": fixed}
    overlaps = []
    for key, item in mechanism.members.items():
        group = groups.setdefault("".join(sorted(item.follows)), {})
        for label, part in mount_bodies("member:"+key, members[key], item.bodies, item.drive_from_member_mm):
            if label in group:
                raise ValueError("ambiguous moving body name")
            bounds = _bounds(part)
            for name, body in group.items():
                if _box_gap(bounds, _bounds(body), _ZERO, _ZERO) <= 1e-6:
                    volume = _common(part, body)
                    # check_groups only samples pairs in different groups.
                    # Even a small penetration here persists along every path.
                    if volume > 0:
                        overlaps.append(dict(member=label, other=name, overlap_mm3=volume))
            group[label] = part
    return groups, overlaps


def check_groups(mechanism, groups, overlaps, points, required, budget):
    axes = review_axes(mechanism, points)
    checks = []
    used = 0
    for first, second in combinations(groups, 2):
        if not first:
            first, second = second, first
        # Subtract the second stage's translation. Its orientation stays fixed.
        relative = [tuple(v*((axis in first)-(axis in second)) for axis, v in zip("XYZ", p))
                    for p in points]
        pair = check_translation(groups[first], groups[second], relative, required, budget-used)
        used += pair["distance_checks"]
        checks.append(dict(pair, relative_to=second or "fixed", moving_axes=first))
    geometry = ("blocked" if overlaps or any(c["status"] == "blocked" for c in checks)
                else "unresolved" if any(c["status"] == "unresolved" for c in checks) else "clear")
    status = max((geometry, axes["status"]), key=("clear", "unresolved", "blocked").index)
    return dict(status=status, geometry_status=geometry, axis_review=axes, group_checks=checks,
                points_mm=points, length_mm=checks[0]["length_mm"], distance_checks=used,
                waypoints_clear=not overlaps and all(c["waypoints_clear"] for c in checks))

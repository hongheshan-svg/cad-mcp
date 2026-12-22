"""Nominal radial seat on a round bar. Generate a trial edit, never a machine setting."""
import math
from typing import Literal

from pydantic import model_validator

from .annular_support import check_annular_support
from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile
from .slot_layout import Allowance, Length, Position
from .step_change import StepChange


class RadialSeat(Strict):
    basis: Label
    original: RingFile
    axis_center_mm: tuple[Position, Position, Position]
    outward: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    bar_radius_mm: Length
    flat_offset_mm: Length
    inner_radius_mm: Length
    outer_radius_mm: Length
    edge_budget_mm: Allowance
    tap_depth_mm: Length
    projection_mm: Length
    tip_reserve_mm: Allowance
    tool_diameter_mm: Length
    depth_step_mm: Length
    max_cut_mm: Allowance

    @model_validator(mode="after")
    def geometry(self):
        if self.flat_offset_mm >= self.bar_radius_mm or self.inner_radius_mm >= self.outer_radius_mm:
            raise ValueError("expected a flat inside the bar and increasing shoulder radii")
        if self.depth_step_mm < .001:
            raise ValueError("trial increment must be at least 0.001 mm")
        return self


def radial_trial(q):
    """Necessary conditions only. Treat the contact strip as infinitely long."""
    r, offset = q.bar_radius_mm, q.flat_offset_mm
    required = q.outer_radius_mm+q.edge_budget_mm
    reserve = q.tap_depth_mm-q.projection_mm-q.tip_reserve_mm

    def section(depth):
        half = math.sqrt(max(0., (r-offset+depth)*(r+offset-depth)))
        evidence = check_annular_support(dict(basis=q.basis, center_mm=[0., 0.],
            inner_radius_mm=q.inner_radius_mm, outer_radius_mm=q.outer_radius_mm,
            strip_y_mm=[-half, half]))
        return dict(depth_mm=depth, half_width_mm=half, edge_margin_mm=half-required,
                    depth_margin_mm=reserve-depth, support=evidence)

    original = section(0.)
    result = dict(status="hold", basis=q.basis, original=original, candidate=None, change=None,
                  max_outer_radius_at_current_flat_mm=max(0., original["half_width_mm"]-q.edge_budget_mm),
                  reasons=[], thread_verified=False, seat_verified=False, production_release=False)
    issues = result["reasons"]
    if reserve < 0:
        issues.append("tap_reserve")
    if original["edge_margin_mm"] >= 0:
        if not issues:
            result["status"] = "no_cut_indicated"
        return result
    if required >= r:
        issues.append("bar_too_small")
        return result
    if q.tool_diameter_mm/2 < required:
        issues.append("tool_too_small")
    minimum = offset-math.sqrt((r-required)*(r+required))
    depth = max(1, math.ceil(minimum/q.depth_step_mm))*q.depth_step_mm
    result["min_cut_mm"] = minimum
    if depth > q.max_cut_mm or depth >= offset:
        issues.append("cut_limit")
    if depth > reserve and "tap_reserve" not in issues:
        issues.append("tap_reserve")
    if issues:
        return result
    trial = section(depth)
    if trial["edge_margin_mm"] < 0:
        issues.append("edge_budget")
        return result
    axis = "XYZ".index(q.outward[-1])
    center = list(q.axis_center_mm)
    coord = center.pop(axis)
    sign = 1 if q.outward[0] == "+" else -1
    span = sorted(coord+sign*x for x in (offset-depth, r+1.))
    edit = dict(name="spotface", operation="remove",
                tool=dict(shape="cylinder", axis=q.outward[-1], center_mm=center,
                          diameter_mm=q.tool_diameter_mm, span_mm=span))
    change = StepChange(basis=q.basis, original=q.original, edits=[edit])
    return dict(result, status="trial_only", candidate=trial, change=change.model_dump(mode="json"))

"""Axial space for an open-end tool on one pair of opposed flats."""
from decimal import Decimal
from math import sqrt

from pydantic import Field, model_validator

from .handle_sweep import HandleScene, handle_screen
from .ir.common import Strict


class SpannerCheck(Strict):
    basis: str = Field(min_length=1, max_length=240, pattern=r"\S")
    head_thickness_max_mm: float | None = Field(default=None, gt=0, le=10000)
    opening_min_mm: float | None = Field(default=None, gt=0, le=10000)
    opening_max_mm: float | None = Field(default=None, gt=0, le=10000)
    handle_scene: HandleScene | None = None
    axial_clearance_mm: float = Field(default=0, ge=0, le=10000)

    @model_validator(mode="after")
    def check_opening(self):
        if (self.opening_min_mm is not None and self.opening_max_mm is not None
                and self.opening_min_mm > self.opening_max_mm):
            raise ValueError("invalid spanner opening range")
        return self


def _mm(value):
    return Decimal(str(value))


def spanner_review(req, profiles, neighbor):
    flats = sorted(profiles["flats"])
    outer = profiles["outer"]
    if (len(flats) != 2 or len(outer) != 2 or outer[0][1] != outer[1][1]
            or any(axis != 0 or offset != 0 for axis, offset, _ in profiles["bores"])):
        raise ValueError("spanner_requires_plain_opposed_flats")
    a, b, z, end = flats[0]
    radius = outer[0][1]
    if (not -radius < z < 0 or end != z or tuple(flats[1]) != (a, b, -z, -z)
            or not outer[0][0] <= a < b <= outer[1][0]
            or any(outside and min(x, tangent) < b and max(x, tangent) > a
                   for x, _, _, outside, tangent in profiles.get("rims", []))):
        raise ValueError("spanner_requires_matching_opposed_flats")
    trials = neighbor["preassembly_trials"]
    if len(trials) != 1 or trials[0]["host_neighbor_path"] != "thread_zone_only":
        raise ValueError("spanner_requires_unique_screened_approach")
    # With the tool following the host, closest approach to the neighbor is at seating.
    right = trials[0]["approach_neighbor"] == "from_high_x"
    edge = neighbor["bounds_mm"][1 if right else 0][0]
    clearance = _mm(req.axial_clearance_mm)
    left = max(_mm(a), _mm(edge)) if right else _mm(a)
    last = _mm(b) if right else min(_mm(b), _mm(edge))
    width = last-left-2*clearance
    across = -2*z
    reasons = []
    missing = [k for k in ("opening_min_mm", "opening_max_mm", "head_thickness_max_mm")
               if getattr(req, k) is None]
    if req.opening_min_mm is not None and req.opening_min_mm <= across:
        reasons.append("no_guaranteed_opening_clearance")
    if req.opening_max_mm is not None and req.opening_max_mm >= radius*2:
        reasons.append("opening_can_clear_round_stock")
    centers = None
    if width <= 0:
        reasons.append("axial_window_closed")
    elif req.head_thickness_max_mm is not None:
        half = _mm(req.head_thickness_max_mm)/2
        if 2*half >= width:
            reasons.append("no_axial_reserve")
        else:
            centers = [float(left+clearance+half), float(last-clearance-half)]
    report = dict(status="risk" if reasons else "missing_tool_limits" if missing else "nominal_candidate",
                flat_x_mm=[a, b], across_mm=across, stock_diameter_mm=2*radius,
                chord_mm=2*sqrt(radius**2-z**2), neighbor_edge_mm=edge,
                neighbor_to_flat_mm=float(_mm(a)-_mm(edge) if right else _mm(edge)-_mm(b)),
                approach=trials[0]["approach_neighbor"], thickness_exclusive_limit_mm=float(max(0, width)),
                center_open_interval_mm=centers, reasons=reasons, missing=missing,
                production_release=False, handle_sweep_verified=False)
    if req.handle_scene:
        path = neighbor[report["approach"]]["host_path"]
        report["handle_screen"] = handle_screen(req.handle_scene, report, path)
    return report

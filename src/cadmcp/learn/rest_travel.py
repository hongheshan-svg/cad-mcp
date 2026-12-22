"""Continuous vertical travel of a rectangular web with two circular tips.

Coordinates are relative to the centre of the support plane, not the seat bottom.
This module only screens design trials and offline observations. It cannot command motion.
"""
from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, StrictBool, model_validator

from ..drawing_delivery import Label
from ..ir.common import Strict
from .orientation_ports import Allowance, HeightSample
from .product_guides import _pad_area
from .step_pair import _common
from .tripod import Coordinate, Distance


class FixedBox(Strict):
    name: Label
    low_mm: tuple[Coordinate, Coordinate, Coordinate]
    high_mm: tuple[Coordinate, Coordinate, Coordinate]

    @model_validator(mode="after")
    def ordered(self):
        if any(a >= b for a, b in zip(self.low_mm, self.high_mm)):
            raise ValueError("non-positive fixture keepout")
        return self


class BeforeClampSample(HeightSample):
    name: Label
    model: Label
    occurrence: Label
    phase: Literal["before_contact", "under_load", "unknown"]
    seated: StrictBool


class ClampTravel(Strict):
    basis: Label
    strokes_mm: list[Distance] = Field(min_length=1, max_length=32)
    lift_error_mm: Allowance
    loading_gap_mm: Distance
    overhead_z_mm: Distance
    fixed_gap_mm: Distance
    keepouts: list[FixedBox] = Field(max_length=32)
    samples: list[BeforeClampSample] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def unique(self):
        for rows in (self.keepouts, self.samples):
            if len({r.name for r in rows}) != len(rows):
                raise ValueError("duplicate obstacle or reading name")
        return self


def _interval_gap(a, b, lo, hi):
    return max(0., lo-b, a-hi)


def _fixed_gap(box, half_span, y, bottom, rise, lift, trial):
    """Minimum over the entire stroke. Extruding each primitive in Z is exact.

    For horizontal position uncertainty subtract the radius before combining with Z.
    """
    (u, v, w), (U, V, W) = box.low_mm, box.high_mm
    radius = trial.tip_diameter_mm/2
    h = radius+trial.stock_edge_mm
    l = half_span+h
    web = bottom+rise
    dx = _interval_gap(-l, l, u, U)
    dy = _interval_gap(y-h, y+h, v, V)
    dz = _interval_gap(web, web+lift+trial.web_thickness_mm, w, W)
    gaps = [(math.hypot(max(0., math.hypot(dx, dy)-trial.position_error_mm), dz), "web")]
    dy = _interval_gap(y, y, v, V)
    dz = _interval_gap(bottom, web+lift, w, W)
    for name, x in (("left", -half_span), ("right", half_span)):
        dx = _interval_gap(x, x, u, U)
        horizontal = max(0., math.hypot(dx, dy)-radius-trial.position_error_mm)
        gaps.append((math.hypot(horizontal, dz), name))
    return min(gaps)


def stroke_window(trial, contacts, half_span, y, rise):
    """All stations use the same lift, referenced to each variant's contact stop."""
    req = trial.travel
    # A vertical drop starts with the bottom of the product above the tallest guide.
    low = max(c["top_mm"]+c.get("entry_height_mm", 0.)-c["z_mm"] for c in contacts)
    low += req.loading_gap_mm+req.lift_error_mm
    high = req.overhead_z_mm-req.fixed_gap_mm-req.lift_error_mm-rise-trial.web_thickness_mm
    high -= max(c["z_mm"] for c in contacts)
    options = []
    for stroke in sorted(set(req.strokes_mm)):
        lift = stroke+req.lift_error_mm
        closest = min(((*_fixed_gap(box, half_span, y, c["z_mm"], rise, lift, trial),
                        box.name, c["model"], c["occurrence"])
                       for c in contacts for box in req.keepouts), default=None)
        reasons = []
        if stroke < low:
            reasons.append("loading")
        if stroke > high:
            reasons.append("overhead")
        if closest and closest[0] < req.fixed_gap_mm:
            reasons.append("fixed_obstacle")
        row = dict(stroke_mm=stroke, rejected_by=reasons)
        if closest:
            gap, part, name, model, occurrence = closest
            row["nearest"] = dict(gap_mm=gap, part=part, obstacle=name, model=model, occurrence=occurrence)
        options.append(row)
    chosen = next((o["stroke_mm"] for o in options if not o["rejected_by"]), None)
    return dict(minimum_lift_mm=low, ceiling_limit_mm=high, options=options, selected_mm=chosen,
                actuation_authorized=False, production_release=False)


def classify_sample(item, sample):
    """Use the named variant and *ordered* pair. A plausible delta alone is insufficient."""
    task = item["task"]
    direction = item.get("direction", {})
    if sample.model != task["model"] or sample.occurrence not in task["alternatives"]:
        return "unbound"
    if sample.phase != "before_contact":
        return "wrong_phase"
    if not sample.seated:
        return "unseated"
    if direction.get("method") != "measurement_trial":
        return "no_port_pair"
    pair = direction["measurement"]["selected"]
    if any(math.dist(a, b) > 1e-6 for a, b in zip(pair["points_xy_mm"], sample.ports_xy_mm, strict=True)):
        return "port_mismatch"
    a, b = sample.heights_mm
    if a is None or b is None:
        return "missing_channel"
    depth = pair["depth_mm"][task["alternatives"].index(sample.occurrence)]
    error = task["direction"]["height_error_per_channel_mm"]+1e-9
    for name, high, low in (("forward_candidate", a, b), ("reverse_candidate", b, a)):
        if abs(low) <= error and abs(high-depth) <= error:
            return name
    return "indeterminate"


def _tip_sweep(x, y, z, radius, height):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1)), radius, height).Shape()


def verify_travel(trial, window, sites, contacts, half_span, y, rise):
    """The web is above the global product maximum. Sweep both tips through the full lift."""
    req = trial.travel
    lift = window["selected_mm"]
    rows, readings = [], []
    by_model = {}
    for site, c in zip(sites, contacts, strict=True):
        body, top, levels, name, _, item = site
        model = c["model"]
        by_model[model] = item
        z = c["z_mm"]
        points = [(-half_span, y), (half_span, y)]
        faces = levels[round(z, 7)]
        row = dict(model=model, occurrence=name,
                   loading_gap_mm=z+lift-req.lift_error_mm-top-c.get("entry_height_mm", 0.),
                   overhead_gap_mm=req.overhead_z_mm-(z+rise+trial.web_thickness_mm+lift+req.lift_error_mm),
                   web_gap_mm=z+rise-top)
        for pose, sign in (("forward", 1), ("half_turn", -1)):
            # A half turn of the workpiece equals a half turn of both probes in its frame.
            areas, volumes = [], []
            for u, v in points:
                sweep = _tip_sweep(sign*u, sign*v, z, c["required_radius_mm"], rise+lift+req.lift_error_mm)
                volumes.append(max(_common(sweep, body), _common(body, sweep)))
                areas.append(_pad_area(faces, sign*u, sign*v, z, trial.tip_diameter_mm/2))
            full = all(abs(a-math.pi*(trial.tip_diameter_mm/2)**2) < 1e-6 for a in areas)
            row[pose] = dict(swept_overlap_mm3=volumes, nominal_contact_mm2=areas, full_contact=full)
            if sign == 1 and (max(volumes) > 0 or not full):
                raise ValueError("tip sweep or contact contradicts the planned approach")
        reverse = row["half_turn"]
        row["half_turn_same_stop_possible"] = (reverse["full_contact"]
                                              and max(reverse["swept_overlap_mm3"]) == 0)
        # An overlap of the *expanded* sweep does not prove a nominal mechanical stop.
        row["pre_contact_check"] = item.get("direction", {}).get("method", "unresolved")
        rows.append(row)
    for sample in req.samples:
        item = by_model.get(sample.model)
        state = classify_sample(item, sample) if item else "unbound"
        readings.append(dict(name=sample.name, state=state, actuation_authorized=False))
    return dict(window, variants=rows, readings=readings, orientation_verified=False,
                fixed_boxes_checked=len(req.keepouts), surroundings_verified=False,
                review_required=True, half_turn_scope="product_only_at_nominal_seating_height")

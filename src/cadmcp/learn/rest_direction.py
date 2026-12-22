"""Screen axial key engagement, then optionally two measurement holes on a three-pad rest."""
from __future__ import annotations

from collections import Counter
import itertools
import math

from pydantic import Field, StrictBool, StrictInt, model_validator

from ..drawing_delivery import Label
from ..ir.common import Strict
from .orientation_ports import Allowance, _clear_above, _floors
from .step_pair import _bounds
from .tripod import Distance, GridLimit, _backed, _radius, _top


class DirectionTrial(Strict):
    basis: Label
    max_recess_mm: Distance
    grid_step_mm: Distance
    search_steps: StrictInt = Field(ge=0, le=8)
    position_error_mm: Allowance
    shift_mm: Allowance
    yaw_deg: float = Field(strict=True, ge=0, le=30, allow_inf_nan=False)
    minimum_web_mm: Distance
    key_diameter_mm: Distance
    height_error_mm: Allowance
    required_gap_mm: Distance
    required_block_mm: Distance
    allow_measurement_holes: StrictBool
    hole_diameter_mm: Distance
    beam_radius_mm: Distance
    height_error_per_channel_mm: Allowance
    additional_difference_mm: Allowance

    @model_validator(mode="after")
    def sizes(self):
        if min(self.grid_step_mm, self.key_diameter_mm, self.hole_diameter_mm,
               self.beam_radius_mm, self.required_block_mm, self.max_recess_mm) < .001:
            raise ValueError("direction trial dimensions too small")
        if self.allow_measurement_holes and self.hole_diameter_mm/2 <= self.beam_radius_mm+self.position_error_mm:
            raise ValueError("beam envelope does not clear the observation hole")
        return self


def _sites(floors, origin, trial):
    """Use the part datum grid, never round after clearance checks."""
    step = trial.grid_step_mm
    x0, y0 = origin
    n = trial.search_steps
    sites = set()
    for face, (x, y) in floors:
        u, v = round((x-x0)/step), round((y0-y)/step)
        lo, hi = _bounds(face[0])
        for i, j in itertools.product(range(-n, n+1), repeat=2):
            a, b = (u+i)*step, (v+j)*step
            if lo[0] < x0+a < hi[0] and lo[1] < y0-b < hi[1]:
                sites.add((a, b))
                if len(sites) > 2048:
                    raise GridLimit("reduce the recess search grid")
    return sorted(sites)


def _find_face(group, u, v, origin, radius):
    faces, _, floors = group
    x0, y0 = origin
    ref = _radius(faces, x0-u, y0+v)
    if ref <= radius + 1e-7:
        return None
    for face, _ in floors:
        room = _radius([face], x0+u, y0-v)
        if room > radius + 1e-7:
            return face[2], min(room, ref) - radius
    return None


def _screen(bodies, groups, sites, req, pads, half_dims, trial, key):
    x0, y0 = req.origin_xy_mm
    radius = (trial.key_diameter_mm if key else trial.hole_diameter_mm)/2
    errors = 2*trial.height_error_per_channel_mm + trial.additional_difference_mm
    lower = trial.required_block_mm + trial.height_error_mm
    options, rejected, best_upper = [], Counter(), None
    for u, v in sites:
        footprint = [[u, v]] if key else [[u, v], [-u, -v]]
        web = min(half_dims[0]-abs(u)-radius, half_dims[1]-abs(v)-radius,
                  *(math.dist(p, q)-req.pad_diameter_mm/2-radius for p in pads for q in footprint))
        web -= trial.position_error_mm
        if not key:
            web = min(web, 2*math.hypot(u, v)-2*(radius+trial.position_error_mm))
        if web < trial.minimum_web_mm:
            rejected["stock_or_pad"] += 1
            continue
        span = (trial.position_error_mm + trial.shift_mm
                + 2*math.hypot(u, v)*math.sin(math.radians(trial.yaw_deg)/2))
        required = (radius if key else trial.beam_radius_mm) + span
        matches = [_find_face(g, u, v, (x0, y0), required) for g in groups]
        if any(m is None for m in matches):
            rejected["insufficient_flat_radius"] += 1
            continue
        depths = [g[1]-m[0] for g, m in zip(groups, matches, strict=True)]
        row = dict(points_xy_mm=footprint, web_mm=web, required_radius_mm=required,
                   residual_radius_mm=min(m[1] for m in matches), depth_mm=depths)
        if key:
            upper = min(depths)-trial.required_gap_mm-trial.height_error_mm
            best_upper = max(upper, best_upper if best_upper is not None else upper)
            if upper-lower <= 1e-7:
                rejected["no_height_interval"] += 1
                continue
            row.update(height_interval_mm=[lower, upper], rise_mm=(lower+upper)/2)
        else:
            if min(depths)-errors <= 1e-7:
                rejected["overlapping_bands"] += 1
                continue
            row.update(forward_delta_mm=[min(depths)-errors, max(depths)+errors],
                       reverse_delta_mm=[-max(depths)-errors, -min(depths)+errors])
        options.append((row, matches))
    evidence = dict(rejected=rejected, short_list=len(options), attempts=0)
    if key:
        evidence.update(minimum_rise_mm=lower, best_upper_bound_mm=best_upper)
    options.sort(key=lambda t: (t[0]["residual_radius_mm"], t[0]["web_mm"]), reverse=True)
    for row, matches in options[:16]:
        u, v = row["points_xy_mm"][0]
        radius = row["required_radius_mm"]
        evidence["attempts"] += 1
        if all(_clear_above(body, x0+u, y0-v, m[0], g[1], radius)
               and _backed(body, x0-u, y0+v, g[1], radius, trial.required_block_mm if key else .001)
               for body, m, g in zip(bodies, matches, groups, strict=True)):
            return dict(evidence, selected=row)
        rejected["blocked_or_unbacked"] += 1
    return dict(evidence, budget_exhausted=len(options) > 16, selected=None)


def screen_direction(bodies, req, pads, dims, trial):
    groups = []
    for body in bodies:
        faces, _, top = _top(body)
        groups.append((faces, top, _floors(body, top, trial.max_recess_mm)))
    sites = _sites(groups[0][2], req.origin_xy_mm, trial)
    if len(sites)*sum(len(g[2]) for g in groups) > 50000:
        raise GridLimit("reduce candidate points or limit recess depth")
    args = (bodies, groups, sites, req, pads, [size/2 for size in dims], trial)
    key = _screen(*args, key=True)
    result = dict(key=key, grid_sites=len(sites), pose_verified=False, detection_verified=False,
                  mechanical_prevention_verified=False)
    if key["selected"]:
        return dict(result, method="key_trial")
    if trial.allow_measurement_holes:
        result["measurement"] = _screen(*args, key=False)
        if result["measurement"]["selected"]:
            return dict(result, method="measurement_trial")
    return dict(result, method="hold")

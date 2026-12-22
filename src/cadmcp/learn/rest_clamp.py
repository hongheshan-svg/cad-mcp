"""Trial two-tip head on alternative workpieces. Vertical rigid-body statics only."""
from __future__ import annotations

from collections import Counter
import math

from pydantic import Field, model_validator

from ..drawing_delivery import Label
from ..ir.common import Strict
from .orientation_ports import Allowance, _clear_above, _floors
from .rest_travel import ClampTravel, stroke_window, verify_travel
from .step_pair import _bounds, _mounted
from .tripod import Coordinate, Distance, GridLimit, _backed, _radius, _top


class VerticalCase(Strict):
    """Net external loads excluding the head, about the support-plane origin. Include weight."""
    name: Label
    downward_n: Coordinate
    mx_nmm: Coordinate
    my_nmm: Coordinate


class ClampTrial(Strict):
    basis: Label
    model: str = Field(pattern="^[a-zA-Z][a-zA-Z0-9_-]{0,49}$")
    part_no: Label
    title: Label
    material: Label
    tip_diameter_mm: Distance
    web_thickness_mm: Distance
    stock_edge_mm: Distance
    top_gap_mm: Distance
    minimum_depth_mm: Distance
    max_recess_mm: Distance
    position_error_mm: Allowance
    shift_mm: Allowance
    yaw_deg: float = Field(strict=True, ge=0, le=30, allow_inf_nan=False)
    half_spans_mm: list[Distance] = Field(min_length=1, max_length=16)
    offsets_y_mm: list[Coordinate] = Field(min_length=1, max_length=9)
    max_tip_share: float = Field(strict=True, ge=.5, lt=1, allow_inf_nan=False)
    minimum_reaction_n: Distance
    pad_mean_limit_mpa: Distance
    tip_mean_limit_mpa: Distance
    cases: list[VerticalCase] = Field(min_length=1, max_length=16)
    force_bands_n: list[tuple[Distance, Distance]] = Field(min_length=1, max_length=16)
    travel: ClampTravel | None = None

    @model_validator(mode="after")
    def validate_trial(self):
        if min(self.half_spans_mm)*2 <= self.tip_diameter_mm:
            raise ValueError("clamp tips must be separate")
        if min(self.minimum_depth_mm, self.tip_diameter_mm, self.top_gap_mm) < .001:
            raise ValueError("clamp trial dimensions too small")
        if len({c.name for c in self.cases}) != len(self.cases) or any(
                low > high for low, high in self.force_bands_n):
            raise ValueError("duplicate load case or reversed force band")
        return self


def _weights(pads):
    # Barycentric coordinates of a unit load at (x,y) are A + B*x + C*y.
    for i, (x, y) in enumerate(pads):
        u, v = pads[(i+1) % 3]
        s, t = pads[(i+2) % 3]
        det = (u-x)*(t-y)-(v-y)*(s-x)
        if abs(det) < 1e-9:
            raise ValueError("degenerate support triangle")
        yield (u*t-v*s)/det, (v-t)/det, (s-u)/det


def reaction_lines(pads, cases, half_span, offset, max_tip_share, position_error):
    """Affine reactions for parallel forces at two tips with uncertain split and common offset."""
    for i, (a, b, c) in enumerate(_weights(pads)):
        # Bound both the eccentricity from unequal load sharing and common XY placement error.
        spread = abs(b)*half_span*(2*max_tip_share-1) + math.hypot(b, c)*position_error
        slopes = [a+c*offset-spread, a+c*offset+spread]
        for case in cases:
            initial = a*case.downward_n + b*case.my_nmm - c*case.mx_nmm
            yield i+1, case.name, initial, slopes


def restrict_force(low, high, initial, slopes, minimum, limit):
    """Intersect a nonnegative force interval with one reaction constraint."""
    for coef, rhs in ((slopes[0], minimum-initial), (-slopes[1], initial-limit)):
        if coef > 0:
            low = max(low, rhs/coef)
        elif coef < 0:
            high = min(high, rhs/coef)
        elif rhs > 0:
            return None
    return (low, high) if low <= high else None


def force_window(seats, trial, half_span, offset):
    """Intersect every Rmin <= a + b*F <= Rmax with both tip pressure limits."""
    low, high = 0., math.pi*(trial.tip_diameter_mm/2)**2*trial.tip_mean_limit_mpa/trial.max_tip_share
    lines = []
    for model, pads, diameter in seats:
        limit = math.pi*(diameter/2)**2*trial.pad_mean_limit_mpa
        for pad, case, initial, slopes in reaction_lines(
                pads, trial.cases, half_span, offset, trial.max_tip_share, trial.position_error_mm):
            bounds = restrict_force(low, high, initial, slopes, trial.minimum_reaction_n, limit)
            if bounds is None:
                return None
            low, high = bounds
            lines.append(dict(model=model, pad=pad, case=case, intercept_n=initial,
                              slopes=slopes, limit_n=limit))
    for row in lines:
        values = [row["intercept_n"]+s*f for s in row["slopes"] for f in (low, high)]
        row["reaction_n"] = [min(values), max(values)]
    return dict(total_force_n=[low, high], reactions=lines,
                bands=[dict(force_n=[l, h], contained=low <= l and h <= high)
                       for l, h in trial.force_bands_n])


def _sites(groups, trial):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.TopAbs import TopAbs_REVERSED

    for item, req, bodies in groups:
        x0, y0 = req.origin_xy_mm
        pose = item["task"]["direction"] or dict(shift_mm=trial.shift_mm, yaw_deg=trial.yaw_deg)
        for name, raw, z in zip(item["task"]["alternatives"], bodies, item["layout"]["plane_z_mm"], strict=True):
            part = _mounted(raw, [[1, 0, 0, -x0], [0, -1, 0, y0], [0, 0, -1, z]])
            top = _bounds(part)[1][2]
            faces = [f for f, _ in _floors(part, top, trial.max_recess_mm)]
            try:
                faces.extend(_top(part)[0])
            except ValueError:
                pass  # A curved upper extreme may still have accessible flats below.
            levels = {}
            for face, edges, height in faces:
                normal = BRepAdaptor_Surface(face).Plane().Axis().Direction().Z()
                if normal*(-1 if face.Orientation() == TopAbs_REVERSED else 1) > 0:
                    levels.setdefault(round(height, 7), []).append((face, edges, height))
            yield part, top, levels, name, pose, item


def _contact(site, x, y, trial):
    body, top, levels, name, pose, item = site
    sweep = pose["shift_mm"] + 2*math.hypot(x, y)*math.sin(math.radians(pose["yaw_deg"])/2)
    radius = trial.tip_diameter_mm/2 + trial.position_error_mm + sweep
    direction = item.get("direction", {})
    if guides := item.get("guides"):
        # Enclose both tips in the web projection. Conservative for the whole Z stroke.
        half_width = trial.tip_diameter_mm/2+trial.stock_edge_mm
        gap = min(math.hypot(max(0., abs(u)-x-half_width), max(0., abs(v-y)-half_width))
                  for u, v in guides["guide_xy_mm"])-guides["outer_radius_mm"]-trial.position_error_mm
        if gap < (trial.travel.fixed_gap_mm if trial.travel else 1e-6):
            return None
    if direction.get("method") == "measurement_trial":
        ports = direction["measurement"]["selected"]["points_xy_mm"]
        if min(math.dist((u, y), p) for u in (-x, x) for p in ports) <= (
                radius + pose["hole_diameter_mm"]/2 + pose["position_error_mm"]):
            return None
    for height in sorted(levels, reverse=True):
        room = min(_radius(levels[height], u, y) for u in (-x, x)) - radius
        if room > 0:
            return dict(occurrence=name, model=item["task"]["model"], z_mm=levels[height][0][2],
                        required_radius_mm=radius, edge_remaining_mm=room, top_mm=top,
                        **({"guide_gap_bound_mm": gap,
                            "entry_height_mm": guides["projection_above_support_mm"]} if guides else {}))


def screen_clamp(groups, trial):
    """Each group has a different seat, all use the same removable head."""
    seats = [(item["task"]["model"], item["layout"]["plate_xy_mm"], req.pad_diameter_mm)
             for item, req, _ in groups]
    sites = list(_sites(groups, trial))
    count = len(set(trial.half_spans_mm))*len(set(trial.offsets_y_mm))
    if count*sum(len(group) for _, _, levels, *_ in sites for group in levels.values()) > 50000:
        raise GridLimit("reduce the clamp grid or recess depth")
    result = dict(status="hold", load_verified=False, production_release=False,
                  trial=trial.model_dump(mode="json", exclude_none=True))
    rejected = Counter()
    ranked = []
    for x in sorted(set(trial.half_spans_mm)):
        for y in sorted(set(trial.offsets_y_mm)):
            window = force_window(seats, trial, x, y)
            if not window or not any(b["contained"] for b in window["bands"]):
                rejected["force"] += 1
                continue
            contacts = [_contact(site, x, y, trial) for site in sites]
            if not all(contacts):
                rejected["face_or_port"] += 1
                continue
            low, high = window["total_force_n"]
            margin = min(c["edge_remaining_mm"] for c in contacts)
            ranked.append(((high-low, margin, -x, -abs(y)), x, y, contacts))
    failed = []
    for _, x, y, contacts in sorted(ranked, key=lambda opt: opt[0], reverse=True)[:16]:
        if not all(_clear_above(site[0], u, y, c["z_mm"], site[1], c["required_radius_mm"])
                   and _backed(site[0], u, y, c["z_mm"], c["required_radius_mm"], trial.minimum_depth_mm)
                   for site, c in zip(sites, contacts, strict=True) for u in (-x, x)):
            rejected["access_or_depth"] += 1
            continue
        rise = math.ceil(max(c["top_mm"]-c["z_mm"] for c in contacts)+trial.top_gap_mm)
        if trial.travel:
            window = stroke_window(trial, contacts, x, y, rise)
            if window["selected_mm"] is None:
                rejected["travel"] += 1
                failed.append(dict(points_xy_mm=[[-x, y], [x, y]], window=window))
                continue
            result["travel"] = verify_travel(trial, window, sites, contacts, x, y, rise)
        for c in contacts:
            c["web_clearance_mm"] = c["z_mm"]+rise-c["top_mm"]
            c["head_rx180_translation_mm"] = [0., y, c["z_mm"]+rise+trial.web_thickness_mm]
        return dict(result, reason="trial_candidate", rejected=dict(rejected), contacts=contacts,
                    tip_height_mm=rise, points_xy_mm=[[-x, y], [x, y]],
                    statics=force_window(seats, trial, x, y))
    if failed:
        result["failed_travel"] = failed
    return dict(result, rejected=dict(rejected),
                reason="depth_check_budget" if len(ranked) > 16 else "no_trial_candidate")

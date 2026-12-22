"""Bound a finite round pin through registered bores, before and after handoff."""
from itertools import combinations
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .finger_search import Nonnegative
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length


class Passage(Strict):
    offset_yz_mm: tuple[Coordinate, Coordinate]
    radial_error_mm: Nonnegative


class Centering(Strict):
    mode: Literal["locked", "passive", "controlled"]
    range_mm: Nonnegative
    residual_mm: Nonnegative | None = None

    @model_validator(mode="after")
    def control(self):
        if (self.mode == "locked") != (self.range_mm == 0):
            raise ValueError("only a locked slide has zero travel")
        if (self.mode == "controlled") != (self.residual_mm is not None):
            raise ValueError("only measured control can credit a residual")
        return self


class PinEntry(Strict):
    basis: Label
    negative_ear: Passage
    eye: Passage
    positive_ear: Passage
    centering: Centering
    length_upper_mm: Length
    travel_tilt_deg: float = Field(strict=True, ge=0, lt=90, allow_inf_nan=False)
    handoff_drift_mm: Nonnegative


def projected_radius(radius, lever, angle):
    """Max radial support over every orientation up to the stated tilt.

    Project an end disc and its centre onto any radial direction. The
    absolute projection u of the pin axis on that direction ranges from
    zero to sin(angle). Its optimum need not be at maximum angle.
    """
    u = min(math.sin(math.radians(angle)), lever/math.hypot(lever, radius))
    return lever*u+radius*math.sqrt(max(0., 1-u*u))


def _point(disks):
    # A nonempty intersection contains a center or a pair of boundary
    # intersections. This includes nested, concentric and tangent disks.
    if any(r < 0 for _, r in disks):
        return None
    points = [p for p, _ in disks]
    for (p, r), (q, s) in combinations(disks, 2):
        d = math.dist(p, q)
        if d == 0 or d > r+s or d < abs(r-s):
            continue
        u, v = ((b-a)/d for a, b in zip(p, q))
        x = (d*d+(r-s)*(r+s))/(2*d)
        h = math.sqrt(max(0., (r-x)*(r+x)))
        points.extend((p[0]+x*u-k*h*v, p[1]+x*v+k*h*u) for k in (-1, 1))
    return next((p for p in points if all(math.dist(p, c) <= r+1e-11 for c, r in disks)), None)


def best_axis(disks, travel):
    """Maximize the least signed radial reserve inside a hard positioning limit."""
    origin = (0., 0.)
    best = origin
    lo = min(r-math.hypot(*c) for c, r in disks)
    hi = min(r for _, r in disks)
    if travel > 0:
        for _ in range(54):
            mid = (lo+hi)/2
            point = _point([(origin, travel)]+[(p, r-mid) for p, r in disks])
            if point is None:
                hi = mid
            else:
                best, lo = point, mid
    norm = math.hypot(*best)
    if norm > travel:
        best = tuple(v*travel/norm for v in best)
    return best, min(r-math.dist(p, best) for p, r in disks)


def corridor(spec, req, tool, check):
    study, fits = spec.pin_entry, spec.fits
    control = study.centering
    radius = fits.pin_mm[1]/2
    search = spec.finger_search
    inset = tool.tail_setback_mm+tool.jaw_width_mm/2
    lever = (max(inset, study.length_upper_mm-inset)+search.size_tolerance_mm/2
             +search.transport.center_error_mm+search.transport.contact_mismatch_mm/2)
    incoming = req["center_error_mm"]
    if control.mode == "controlled":
        uncertainty = control.residual_mm
        correction = incoming+uncertainty
        available = control.range_mm-correction
    else:
        # Without measured centering, free motion may make the offset worse.
        uncertainty = incoming+control.range_mm
        correction = control.range_mm
        available = 0.
    push_error = uncertainty+study.handoff_drift_mm
    feed = projected_radius(radius, lever, study.travel_tilt_deg)+uncertainty
    push = projected_radius(radius, study.length_upper_mm, study.travel_tilt_deg)+push_error
    # Account for the entire slide excursion inside the previously checked
    # sweep, including the unloaded opening and the blade during transfer.
    opening = max(abs(g-req["open_target_mm"]) for g in check["open_gap_mm"])/2
    free = req["free_error_mm"]+spec.pin_drive.alignment_error_mm+search.size_tolerance_mm
    headroom = tool.margin_mm-max(req["loaded_sweep_mm"], opening+free)
    headroom = min(headroom-correction, tool.margin_mm-push_error,
                   check["release_per_jaw_mm"]-spec.pin_drive.release_min_mm-correction-study.handoff_drift_mm)
    disks, rows = [], []
    for name in ("negative_ear", "eye", "positive_ear"):
        band = getattr(study, name)
        bore = fits.eye_mm if name == "eye" else fits.bore_mm
        if bore is None:
            return dict(issues=["eye_limits_missing"], screened=False)
        limit = bore[0]/2-band.radial_error_mm
        disks.append((band.offset_yz_mm, limit-max(feed, push)))
        rows.append(dict(member=name, usable_radius_mm=limit, offset_yz_mm=band.offset_yz_mm))
    # Preserve margin for correcting the slide as well as at the bores.
    # A passive float has no programmable setpoint.
    capacity = min(available, headroom)
    if control.mode == "controlled" and capacity > 0:
        point, _ = best_axis([*disks, ((0., 0.), capacity)], capacity)
    else:
        point = (0., 0.)
    reserve = min(r-math.dist(p, point) for p, r in disks)
    for row in rows:
        gap = row["usable_radius_mm"]-math.dist(point, row["offset_yz_mm"])
        row.update(feed_reserve_mm=gap-feed, push_reserve_mm=gap-push)
    issues = []
    if control.mode == "controlled" and available <= math.hypot(*point)+1e-8:
        issues.append("correction_travel")
    if headroom <= math.hypot(*point)+1e-8:
        issues.append("correction_outside_tool_sweep")
    if max(feed, push)+math.hypot(*point) > spec.source.axle_bore_mm/2:
        issues.append("outside_registered_pin_sweep")
    if reserve <= 1e-8:
        issues.append("no_common_axis")
    shift = math.hypot(*point)
    return dict(issues=issues, screened=not issues, mode=control.mode, target_yz_mm=point,
                grip_lever_mm=lever, push_lever_mm=study.length_upper_mm, incoming_mm=incoming,
                feed_radius_mm=feed, push_radius_mm=push, common_reserve_mm=reserve, bores=rows,
                bore_only_error_limit_mm=reserve+uncertainty,
                required_motion_mm=correction+shift, tool_reserve_mm=headroom-shift,
                travel_reserve_mm=available-shift, installation_verified=False)


def screen_entry(spec, tool, report, geometry):
    drive = report["drive"]
    cases = {}
    accepted = {}
    for i in drive["eligible"]:
        trial = drive["rows"][str(i)]
        for name in trial["candidates"]:
            result = corridor(spec, trial["requirements"], tool, trial["checks"][name])
            cases.setdefault(str(i), {})[name] = result
            if result["screened"]:
                accepted.setdefault(str(i), []).append(name)
    report["entry"] = dict(basis=spec.pin_entry.basis, geometry=geometry, rows=cases, accepted=accepted,
                           installation_verified=False, production_release=False,
                           pending=["angular_and_position_measurements", "pin_to_blade_contact",
                                    "alignment_hardware_sweep", "retention_and_loss_of_power"])
    report["eligible"] = [i for i in drive["eligible"] if str(i) in accepted]

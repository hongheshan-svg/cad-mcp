"""Parallel-axis fit study for an undeformed circular tip and a through bore."""
from typing import Annotated

from pydantic import Field

from .ir.common import Strict

Allowance = Annotated[float, Field(ge=0, le=1e5)]


class TipFitStudy(Strict):
    basis: str = Field(min_length=1, max_length=300, pattern=r"\S")
    max_axis_offset_mm: Allowance
    bore_diameter_loss_mm: Allowance
    tip_diameter_gain_mm: Allowance
    initial_gap_loss_mm: Allowance
    check_travel_mm: list[Allowance] = Field(min_length=1, max_length=12)


def _minimum(bands, bore, depth):
    # Minimise B(t)-R(s) for the entire path, including both faces of a step.
    # Each band pair gives a rectangle clipped by s+t <= depth. The linear
    # objective reaches its minimum at a corner or the clipping line's ends.
    best = None
    for i, band in enumerate(bands):
        a, b = band.x_min_mm, band.x_max_mm
        u, v = band.radius_at_min_mm, band.radius_at_max_mm
        for j, ((c, r), (d, q)) in enumerate(zip(bore, bore[1:])):
            if a+c > depth:
                continue
            right, top = min(b, depth-c), min(d, depth-a)
            for s, t in ((a, c), (right, c), (a, top),
                         (right, min(d, depth-right)), (min(b, depth-top), top)):
                gap = r+(q-r)*(t-c)/(d-c) - (u+(v-u)*(s-a)/(b-a))
                candidate = (gap, s+t, s, t, i, j)
                if best is None or candidate < best:
                    best = candidate
    return best


def _first(bands, bore):
    # At contact, penetration equals distance behind tip plus depth into bore.
    # On each (tip, bore) band pair the radius inequality cuts a rectangle
    # by a half-plane. Its earliest feasible point is a corner or edge crossing.
    best = None
    for i, band in enumerate(bands):
        s0, s1 = band.x_min_mm, band.x_max_mm
        u, v = band.radius_at_min_mm, band.radius_at_max_mm
        for j, ((t0, r), (t1, q)) in enumerate(zip(bore, bore[1:])):
            if u >= r:
                s, t = s0, t0
            else:
                candidates = []
                for t_edge, radius in ((t0, r), (t1, q)):
                    if u < radius <= v:
                        candidates.append((s0+(s1-s0)*(radius-u)/(v-u), t_edge))
                for s_edge, radius in ((s0, u), (s1, v)):
                    if q <= radius < r:
                        candidates.append((s_edge, t0+(t1-t0)*(r-radius)/(r-q)))
                if not candidates:
                    continue
                s, t = min(candidates, key=sum)
            candidate = (s+t, s, t, i, j, r+(q-r)*(t-t0)/(t1-t0))
            if best is None or candidate < best:
                best = candidate
    return best if best and best[0] <= bands[-1].x_max_mm+1e-9 else None


def fit_study(req, bore):
    study = req.fit_study
    bands = req.tip.bands
    gap = req.initial_gap_mm-study.initial_gap_loss_mm
    if gap < 0:
        raise ValueError("fit_study_initial_overlap")
    offset = study.max_axis_offset_mm
    loss = (study.bore_diameter_loss_mm+study.tip_diameter_gain_mm)/2
    if offset+study.bore_diameter_loss_mm/2 >= min(r for _, r in bore):
        raise ValueError("fit_study_axis_outside_bore")
    consumed = offset+loss
    hit = _first(bands, [(x, r-consumed) for x, r in bore])
    rows = []
    for travel in sorted(set(study.check_travel_mm)):
        depth = travel-gap
        if depth > bands[-1].x_max_mm+1e-9:
            raise ValueError("fit_study_beyond_profile")
        row = dict(travel_mm=travel, max_penetration_mm=depth, status="before_entry")
        if depth >= 0:
            budget, critical, s, t, i, j = _minimum(bands, bore, depth)
            margin = budget-consumed
            row.update(nominal_path_gap_at_max_depth_mm=budget, remaining_radial_gap_mm=margin,
                       axis_offset_contact_limit_mm=budget-loss, critical_penetration_mm=critical,
                       behind_tip_mm=s, bore_depth_mm=t, tip_band_index=i, bore_band_from_entry=j,
                       status="clear" if margin > 1e-9 else "contact" if margin >= -1e-9 else "overlap")
        rows.append(row)
    return dict(inputs=study.model_dump(), min_initial_gap_mm=gap, radial_consumption_mm=consumed,
                earliest_travel_mm=gap+hit[0] if hit else None,
                earliest_penetration_mm=hit[0] if hit else None, checks=rows,
                scope="parallel_axes_uniform_diameter_extremes", production_release=False)

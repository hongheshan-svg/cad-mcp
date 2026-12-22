"""Shared settings for a direct cylinder and a separate adjustable rigid stop."""
from fractions import Fraction

from pydantic import Field, model_validator

from .guided_axis import (
    HandoffVariant, _Allowance, _Input, _Interval, _Length, _axis_limits, _budget_limits,
)


class SettingStation(HandoffVariant):
    projection_range_mm: _Interval = Field(description="计入接头与锁母误差后允许设定的杆尖越面长度")
    setback_range_mm: _Interval = Field(description="计入安装误差后止挡相对存档的可调量，正值远离移动件")
    operating_gap_mm: _Allowance
    overrun_mm: _Allowance = Field(description="最晚接触后继续向止挡运动的附加位移，包括压缩和变形")
    max_excursion_mm: _Allowance = Field(description="从工作端到最晚制停位置允许的总越程")

    @model_validator(mode="after")
    def limits(self):
        axis = self.drive
        travel = axis.required_offsets_mm
        if not travel or not travel[0] <= 0 <= travel[1] or travel[0] == travel[1]:
            raise ValueError("require travel including the saved reference")
        if len(axis.stops) != 1 or set(self.budget.stop_errors_mm) != {axis.stops[0].name}:
            raise ValueError("require one rigid stop and its error bound")
        if not 0 <= self.projection_range_mm[0] <= self.projection_range_mm[1]:
            raise ValueError("invalid projection range")
        if self.setback_range_mm[0] > self.setback_range_mm[1]:
            raise ValueError("inverted setback range")
        return self


class AxisSetting(_Input):
    basis: str = Field(pattern=r"\S")
    stations: dict[str, SettingStation] = Field(min_length=1, max_length=16)
    projections_mm: list[_Allowance] = Field(min_length=1, max_length=64)
    setbacks_mm: list[_Length] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def candidates(self):
        if (any(not name.strip() for name in self.stations)
                or len({name.strip().casefold() for name in self.stations}) != len(self.stations)):
            raise ValueError("require distinct station names")
        for values in (self.projections_mm, self.setbacks_mm):
            if len(set(values)) != len(values):
                raise ValueError("duplicate setting")
        if len(self.stations)*len(self.projections_mm)*len(self.setbacks_mm) > 8192:
            raise ValueError("too many station and setting combinations")
        return self


def _mm(value):
    return Fraction(str(value))


def _station(row):
    axis, budget = row.drive, row.budget
    stop, = axis.stops
    toward = 1 if stop.toward == "+" else -1
    sign, _, extension, _, guide, drive = _axis_limits(axis)
    guide, drive, _ = _budget_limits(budget, sign, guide, drive, [])
    origin = _mm(axis.projection_mm)
    contact = _mm(stop.fixed_face_mm) - _mm(stop.moving_face_mm)
    error = _mm(budget.stop_errors_mm[stop.name])
    start, end = map(_mm, axis.required_offsets_mm)
    target = end if toward > 0 else start
    pmin, pmax = map(_mm, row.projection_range_mm)
    smin, smax = map(_mm, row.setback_range_mm)
    gap, overrun, maximum = map(_mm, (row.operating_gap_mm, row.overrun_mm, row.max_excursion_mm))

    def measure(projection, setback):
        delta = projection - origin
        nominal = contact + toward*setback
        early = nominal - toward*error
        late = nominal + toward*error
        limit = late + toward*overrun
        # One continuous interval covers all requested positions and travel
        # up to the worst stop. Keep a too-early stop as a separate failure.
        lo, hi = min(start, limit), max(end, limit)
        margins = dict(projection_low=projection-pmin, projection_high=pmax-projection,
                       setback_low=setback-smin, setback_high=smax-setback,
                       operating_gap=toward*(early-target)-gap, excursion=maximum-toward*(limit-target),
                       guide_low=lo-guide[0], guide_high=guide[1]-hi,
                       drive_low=lo-drive[0]+sign*delta, drive_high=drive[1]-sign*delta-hi)
        return margins, dict(projection_mm=float(projection), setback_mm=float(setback),
                             fixed_face_mm=float(_mm(stop.fixed_face_mm)+toward*setback),
                             reference_gap_mm=float(toward*nominal), early_gap_mm=float(toward*(early-target)),
                             contact_mm=float(nominal), earliest_contact_mm=float(early),
                             latest_contact_mm=float(late), worst_stop_mm=float(limit),
                             screened_offsets_mm=[float(lo), float(hi)],
                             extension_range_mm=sorted(float(extension+delta+sign*x) for x in (lo, hi)),
                             margins_mm={k: float(v) for k, v in margins.items()},
                             failures=[k for k, v in margins.items() if v < 0])
    minimum = max(smin, gap + error - toward*(contact-target))
    return origin, measure, minimum, sign


def _continuous(stations):
    # Beyond the smallest common setback satisfying all early gaps and
    # adjustment minima, the swept interval can only grow. The projection
    # interval here is therefore the widest possible one across all setbacks.
    setback = max(x[2] for x in stations.values())
    rows, lows, highs = {}, [], []
    for name, (origin, measure, _, sign) in stations.items():
        margins, _ = measure(origin, setback)
        left, right = margins.pop("drive_low"), margins.pop("drive_high")
        # Increasing projection adds extension regardless of the coordinate
        # direction. Convert both signed end margins to projection bounds.
        if sign < 0:
            left, right = right, left
        low = origin - min(margins.pop("projection_low"), left)
        high = origin + min(margins.pop("projection_high"), right)
        lows.append(low)
        highs.append(high)
        rows[name] = dict(non_projection_failures=[k for k, v in margins.items() if v < 0],
                          projection_lower_mm=float(low), projection_upper_mm=float(high),
                          stroke_shortfall_mm=float(max(0, -left-right)))
    lo, hi = max(lows), min(highs)
    possible = lo <= hi and not any(r["non_projection_failures"] for r in rows.values())
    return dict(minimum_setback_mm=float(setback), stations=rows, feasible=possible,
                projection_range_at_minimum_mm=[float(lo), float(hi)] if possible else None,
                projection_shortfall_mm=float(max(0, lo-hi)))


def plan_axis_setting(request: AxisSetting | dict):
    """Compare adjustments without moving either target or translating the cylinder."""
    q = AxisSetting.model_validate(request)
    stations = {name: _station(row) for name, row in q.stations.items()}

    def compare(projections, setbacks):
        best = None
        count = 0
        for projection in projections:
            for setback in setbacks:
                rows, margins, changes = {}, {}, []
                for name, (origin, measure, _, _) in stations.items():
                    value = origin if projection is None else projection
                    signed, rows[name] = measure(value, setback)
                    margins.update({(name, k): v for k, v in signed.items()})
                    changes.append(abs(value-origin))
                worst = min(margins.values())
                count += int(worst >= 0)
                rank = (worst, -max(changes)-abs(setback), -abs(setback))
                if best is None or rank > best[0]:
                    best = rank, dict(projection_mm=None if projection is None else float(projection),
                                      setback_mm=float(setback), stations=rows, worst_margin_mm=float(worst),
                                      limiting=[dict(station=n, constraint=k) for (n, k), v in margins.items()
                                                if v == worst])
        result = best[1]
        return dict(evaluated=len(projections)*len(setbacks), feasible=count,
                    trial=result if count else None, closest_rejected=None if count else result)

    projections = sorted(map(_mm, q.projections_mm))
    setbacks = sorted(map(_mm, q.setbacks_mm))
    return dict(status="hold", production_release=False, motion_authorized=False, purchase_authorized=False,
                request=q.model_dump(mode="json"), continuous=_continuous(stations), saved=compare([None], [0]),
                stop_only=compare([None], setbacks), rod_only=compare(projections, [0]),
                paired=compare(projections, setbacks),
                pending=["thread_and_locknut", "stop_mount_and_contact", "opposite_end_protection",
                         "swept_solids", "loads_and_stopping_energy", "installation_and_cost"])

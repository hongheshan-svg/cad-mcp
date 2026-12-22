"""Straight-line impact on one damper. All ratings are caller-supplied.

AirTAC ACA/ACJ, "Calculation of energy under load state" (PDF page 5):
https://global.airtac.com/upload/ACA%2CACJ-Series-Shock-Absorber-202505150943150776.PDF#page=5
For the equivalent-mass convention only, see ACE, "Mass with propelling force":
https://www.ace-ace.com/com/service-downloads/knowledge/calculation-bases-for-the-design-of-industrial-shock-absorbers.html
No supplier's ratings, curves or test conditions are transferred to another.
"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .pneumatic_screen import Nonnegative, Positive, Source


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False,
                              str_strip_whitespace=True, revalidate_instances="always")


class DamperCandidate(_Record):
    """Limits for one exact suffix. Reserve is the required unused end travel."""

    model: Source
    manufacturer: Source | None = None
    rating_source: Source | None = None
    max_speed_m_s: Positive | None = None
    max_energy_J: Positive | None = None
    max_energy_J_h: Positive | None = None
    max_effective_mass_kg: Positive | None = None
    stroke_mm: Positive | None = None
    reserve_mm: Nonnegative | None = None

    @model_validator(mode="after")
    def _travel(self):
        if self.stroke_mm is not None and self.reserve_mm is not None and self.reserve_mm >= self.stroke_mm:
            raise ValueError("reserve must leave positive usable stroke")
        return self


class DamperDuty(_Record):
    """One repeated impact. No parallel load sharing or motion inferred from CAD.

    Use speed at first contact, actual deceleration travel and constant assisting
    force excluding gravity. Count impacts of this duty in the busiest hour.
    """

    occurrence: Source
    purchase_model: Source | None = None
    purchase_source: Source | None = None
    native_model: Source | None = None
    native_source: Source | None = None
    duty_source: Source | None = None
    direction: Literal["horizontal", "down"] | None = None
    moving_mass_kg: Positive | None = None
    impact_speed_m_s: Positive | None = None
    assisting_force_N: Nonnegative | None = None
    gravity_m_s2: Positive | None = None
    compression_mm: Positive | None = None
    impacts_per_hour: Positive | None = None
    candidates: list[DamperCandidate] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self):
        ids = [((item.manufacturer or "").casefold(), item.model.casefold()) for item in self.candidates]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate manufacturer and model")
        return self


def _value(x):
    # Keep decimal inputs exact through the limit checks (e.g. 0.3 - 0.2 - 0.1).
    return Fraction(str(x)) if x is not None else None


def _numbers(values):
    result = {}
    for key, value in values.items():
        if value is None:
            result[key] = None
            continue
        try:
            number = float(value)
        except OverflowError as exc:
            raise ValueError(f"{key} out of range") from exc
        if not math.isfinite(number) or (not number and value):
            raise ValueError(f"{key} out of range")
        result[key] = number
    return result


def _demand(req):
    mass = _value(req.moving_mass_kg)
    speed = _value(req.impact_speed_m_s)
    thrust = _value(req.assisting_force_N)
    compression = _value(req.compression_mm)
    gravity = None
    if req.direction == "horizontal":
        gravity = Fraction(0)
    elif req.direction == "down" and mass is not None and req.gravity_m_s2 is not None:
        gravity = mass * _value(req.gravity_m_s2)
    kinetic = work = energy = hourly = effective = None
    if mass is not None and speed is not None:
        kinetic = mass * speed**2 / 2
    if gravity is not None and thrust is not None and compression is not None:
        work = (gravity + thrust) * compression / 1000
    if kinetic is not None and work is not None:
        energy = kinetic + work
        effective = 2 * energy / speed**2
        if req.impacts_per_hour is not None:
            hourly = energy * _value(req.impacts_per_hour)
    return dict(impact_speed_m_s=speed, compression_mm=compression, gravity_along_motion_N=gravity,
                kinetic_energy_J=kinetic, propelling_energy_J=work, energy_J=energy,
                energy_J_h=hourly, effective_mass_kg=effective)


def _compare(req, item, demand):
    limits = dict(impact_speed_m_s=_value(item.max_speed_m_s), energy_J=_value(item.max_energy_J),
                  energy_J_h=_value(item.max_energy_J_h), effective_mass_kg=_value(item.max_effective_mass_kg))
    margins = {k: limit - demand[k] for k, limit in limits.items() if limit is not None and demand[k] is not None}
    if item.stroke_mm is not None and demand["compression_mm"] is not None:
        margins["stroke_mm"] = _value(item.stroke_mm) - demand["compression_mm"]
        if item.reserve_mm is not None:
            margins["usable_stroke_mm"] = margins["stroke_mm"] - _value(item.reserve_mm)
    exceeded = [key for key, margin in margins.items() if margin < 0]
    return dict(model=item.model, manufacturer=item.manufacturer, status="exceeded" if exceeded else "hold",
                matches_purchase_model=None if req.purchase_model is None else req.purchase_model == item.model,
                matches_native_model=None if req.native_model is None else req.native_model == item.model,
                missing=[key for key, value in item.model_dump().items() if value is None],
                margins=_numbers(margins), exceeded=exceeded,
                pending=["speed_energy_curve", "effective_mass_definition", "reset_time", "installation"])


def screen_damper_duty(request: DamperDuty | dict) -> dict:
    """Compare independent scalar limits only. Even positive margins cannot select a model.

    Energies and mass use the same duty for every candidate, never a candidate's
    full stroke. Hourly capacity cannot establish the minimum time between hits.
    """
    req = DamperDuty.model_validate(request)
    inputs = req.model_dump(mode="json")
    missing = [key for key, value in inputs.items() if value is None
               and not (key == "gravity_m_s2" and req.direction == "horizontal")]
    if not req.candidates:
        missing.append("candidates")
    conflicts = []
    if req.purchase_model and req.native_model and req.purchase_model != req.native_model:
        conflicts.append("model_conflict")
    demand = _demand(req)
    rows = [_compare(req, item, demand) for item in req.candidates]
    return dict(request=inputs, status="hold", production_release=False, selection=None,
                missing=missing, conflicts=conflicts, demand=_numbers(demand), candidates=rows,
                pending=["installed_identity", "duty_validation", "safety_review"])

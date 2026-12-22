"""Screen linear actuator duties per active occurrence, without catalogue defaults.

Both chamber pressures are gauge values at the actuator during this duty.
Effective areas refer to the complete actuator. A pair of identical cylinders
in the purchasing list is not evidence of load sharing.
"""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

Positive = Annotated[float, Field(gt=0)]
Nonnegative = Annotated[float, Field(ge=0)]
Source = Annotated[str, Field(min_length=1)]
Active = Annotated[dict[Source, Source], Field(min_length=1)]
_active = TypeAdapter(Active)


class Duty(BaseModel):
    """Inputs for a confirmed double-acting actuator, evaluated per occurrence."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True)

    model: Source
    occurrence: Source
    geometry_source: Source | None = None
    duty_source: Source | None = None
    push_area_mm2: Positive | None = None
    pull_area_mm2: Positive | None = None
    usable_stroke_mm: Positive | None = None
    required_stroke_mm: Positive | None = None
    supply_min_MPa: Positive | None = None
    exhaust_max_MPa: Nonnegative | None = None
    push_loss_N: Nonnegative | None = None
    pull_loss_N: Nonnegative | None = None
    required_push_N: Nonnegative | None = None
    required_pull_N: Nonnegative | None = None

    @model_validator(mode="after")
    def _nonempty_load(self):
        if self.required_push_N == self.required_pull_N == 0:
            raise ValueError("at least one direction needs a positive force requirement")
        return self


def single_rod_areas(bore_mm: float, rod_mm: float) -> dict[str, float]:
    """Geometric areas for a confirmed single-piston, single-rod cylinder only."""
    if not (all(type(x) in (float, int) and math.isfinite(x) for x in (bore_mm, rod_mm))
            and 0 < rod_mm < bore_mm):
        raise ValueError("expected 0 < rod diameter < bore diameter in mm")
    return dict(push_area_mm2=math.pi / 4 * bore_mm ** 2,
                pull_area_mm2=math.pi / 4 * (bore_mm ** 2 - rod_mm ** 2))


def screen(duty: Duty | dict) -> dict:
    """Compute only supported margins and preserve missing fields even on failure."""
    if isinstance(duty, Duty):
        duty = duty.model_dump()
    values = Duty.model_validate(duty).model_dump()
    missing = [k for k, v in values.items() if v is None]
    margins = {}
    available = {}
    if values["usable_stroke_mm"] is not None and values["required_stroke_mm"] is not None:
        margins["stroke_mm"] = values["usable_stroke_mm"] - values["required_stroke_mm"]
    for side, reverse in (("push", "pull"), ("pull", "push")):
        keys = ("supply_min_MPa", "exhaust_max_MPa", side + "_area_mm2", reverse + "_area_mm2",
                side + "_loss_N")
        if any(values[k] is None for k in keys):
            continue
        supply, exhaust, area, opposite, loss = (values[k] for k in keys)
        force = supply * area - exhaust * opposite - loss
        if not math.isfinite(force):
            raise ValueError("force calculation overflow")
        available[side + "_N"] = force
        required = values["required_" + side + "_N"]
        if required is not None:
            margins[side + "_N"] = force - required
            if not math.isfinite(margins[side + "_N"]):
                raise ValueError("force margin calculation overflow")
    deficits = [name for name, value in margins.items() if value < 0]
    status = "deficit" if deficits else "missing_inputs" if missing else "review_only"
    return dict(status=status, inputs=values, missing=missing, deficits=deficits, available=available,
                margins=margins, selection=None)


def screen_duties(active: Active, duties: list[Duty | dict]) -> dict:
    """Require one independent duty per declared occurrence before review."""
    models = {}
    for occurrence, model in _active.validate_python(active, strict=True).items():
        occurrence, model = occurrence.strip(), model.strip()
        if not occurrence or not model:
            raise ValueError("active occurrence and model must be nonempty")
        if occurrence in models:
            raise ValueError(f"duplicate active occurrence {occurrence}")
        models[occurrence] = model
    if not isinstance(duties, list):
        raise ValueError("duties must be a list")
    supplied = {}
    for duty in duties:
        row = screen(duty)
        occurrence = row["inputs"]["occurrence"]
        if occurrence in supplied:
            raise ValueError(f"duplicate duty occurrence {occurrence}")
        if occurrence not in models:
            raise ValueError(f"unknown or suppressed occurrence {occurrence}")
        if row["inputs"]["model"] != models[occurrence]:
            raise ValueError(f"duty model must match {models[occurrence]} for {occurrence}")
        supplied[occurrence] = row
    # Iterate the declared scope so that a missing duty holds the whole set,
    # even when another occurrence with the same model has sufficient force.
    missing = [key for key in models if key not in supplied]
    reports = {key: supplied[key] if key in supplied else screen(dict(occurrence=key, model=model))
               for key, model in models.items()}
    ready = all(row["status"] == "review_only" for row in reports.values())
    return dict(status="review_only" if ready else "hold", missing_occurrences=missing,
                duties=reports, selection=None)

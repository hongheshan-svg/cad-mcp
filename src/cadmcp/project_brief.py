"""Bind linear requirements to trial part drawings and an optional flat assembly."""
from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints, field_validator

from .ir import AssemblySpec, DrawingSpec
from .ir.common import Strict

Text = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S(?:.*\S)?$")]
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
# The offline resolver materializes a transform and a bounding box per instance.
_MAX_PREVIEW_INSTANCES = 100_000


class DimensionInput(Strict):
    value_mm: Number
    source: Text


class PartDemand(Strict):
    function: Text
    part_no: Text
    basis: Text
    # For each driving dimension in mm, a weighted sum of named input lengths.
    drivers_mm: dict[Text, dict[Text, Number]] = Field(min_length=1)
    checks: list[Text] = Field(min_length=1)


class AssemblyDemand(PartDemand):
    model: Text
    quantities: dict[Text, Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1)


class AssemblyTemplate(Strict):
    assembly: AssemblySpec
    drawing: DrawingSpec

    @field_validator("assembly", mode="before")
    @classmethod
    def _no_boolean_counts(cls, raw):
        # Num accepts floats. Reject JSON booleans before they can become 0 or 1.
        if isinstance(raw, dict):
            params = raw.get("parameters")
            if isinstance(params, dict) and any(isinstance(v, bool) for v in params.values()):
                raise ValueError("expected numeric assembly parameters or expressions")
            components = raw.get("components")
            if isinstance(components, (list, tuple)):
                for component in components:
                    array = component.get("array") if isinstance(component, dict) else None
                    if isinstance(array, dict) and isinstance(array.get("count"), bool):
                        raise ValueError("expected an integer array count or expression")
        return raw


class ProjectBrief(Strict):
    project: Text
    revision: Text
    inputs: dict[Text, DimensionInput] = Field(min_length=1)
    parts: dict[Text, PartDemand] = Field(min_length=1)
    assembly: AssemblyDemand | None = None

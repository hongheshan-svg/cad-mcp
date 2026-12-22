"""References into registered model specs and cross-model arithmetic links."""

import keyword

from pydantic import ConfigDict, Field, field_validator

from ..expr import names_in
from .common import Strict


class ParameterRef(Strict):
    model_config = ConfigDict(revalidate_instances="always")

    model: str = Field(strict=True, min_length=1)
    parameter: str = Field(strict=True, min_length=1)

    @field_validator("model", "parameter")
    @classmethod
    def _identifier(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("expected a name without surrounding whitespace")
        return value


class ParameterLink(Strict):
    model_config = ConfigDict(revalidate_instances="always")

    target: ParameterRef
    inputs: dict[str, ParameterRef] = Field(min_length=1)
    expression: str = Field(strict=True, min_length=1)

    @field_validator("inputs")
    @classmethod
    def _aliases(cls, inputs: dict[str, ParameterRef]) -> dict[str, ParameterRef]:
        for name in inputs:
            if not name.isidentifier() or keyword.iskeyword(name) or names_in(name) != {name}:
                raise ValueError(f"invalid or reserved parameter alias {name!r}")
        return inputs

    @field_validator("expression")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("expected a non-empty expression")
        return value

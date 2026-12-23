"""输入字段的公共类型和结果包装。"""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ir.common import Strict

Text = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"\S")]
Pos = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0, le=1e9)]
NonNeg = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0, le=1e9)]
Coord = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e9, le=1e9)]
Friction = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0, le=1)]
Safety = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=1, le=100)]
Count = Annotated[int, Field(strict=True, ge=1, le=10_000_000)]
G = 9.81

__all__ = ["G", "Coord", "Count", "Friction", "NonNeg", "Pos", "Safety", "Strict", "Text", "noted", "unique"]


def noted(result: dict[str, Any], assumptions: list[str], not_covered: list[str]) -> dict[str, Any]:
    return dict(result, assumptions=assumptions, not_covered=not_covered)


def unique(names: list[str], what: str) -> None:
    if len({n.strip().casefold() for n in names}) != len(names):
        raise ValueError(f"{what}名称重复")

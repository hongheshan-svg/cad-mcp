"""Declared cutting envelopes on a centred X-axis turned body, in millimetres."""
from typing import Annotated

from pydantic import Field

from .ir.common import Strict

Size = Annotated[float, Field(strict=True, ge=.001, le=10000)]
Position = Annotated[float, Field(strict=True, ge=-10000, le=10000)]


class DrillBand(Strict):
    diameter_mm: Size
    length_mm: Size

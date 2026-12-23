"""Compare exact interference records with fixed round gauges in a moving plate."""
from typing import Literal

from pydantic import Field

from .ir.common import Strict
from .joint_loads import Row
from .joint_preload import Source
from .screw_readback import ScrewHit

Matrix = tuple[Row, Row, Row, Row]
_TOL = 1e-6


class SlotPartIdentity(Strict):
    configuration: Source
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SlotObservation(Strict):
    name: Source
    parts: dict[Source, SlotPartIdentity] | None = Field(None, max_length=1024)
    transforms_mm: dict[Source, Matrix] = Field(min_length=2, max_length=1024)
    method: Literal["exact"]
    count: int = Field(strict=True, ge=0)
    hits: list[ScrewHit] = Field(max_length=4096)
    unconfirmed_count: int = Field(strict=True, ge=0)

"""Size stepped gripper pads from one or more registered pickup poses."""
from typing import Annotated

from pydantic import Field

from .geom.brep import (
    face_area as _face_area,
)

Length = Annotated[float, Field(strict=True, ge=.001, le=10000, allow_inf_nan=False)]
Coordinate = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e6, le=1e6)]
Row = tuple[Coordinate, Coordinate, Coordinate, Coordinate]
Pose = tuple[Row, Row, Row, Row]
EPS = 1e-6

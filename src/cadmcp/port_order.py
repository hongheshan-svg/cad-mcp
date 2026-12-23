"""Sequential installation of fittings on multiple faces, with fixed surroundings."""

from pydantic import model_validator

from .ir.common import Strict
from .jaw_pickup import Pose
from .ring_plate import RingFile
from .slot_layout import Position
from .stepped_joint import _rigid_matrix

Shift = tuple[Position, Position, Position]


class FixedPart(Strict):
    part: RingFile
    pose: Pose

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.pose)
        return self

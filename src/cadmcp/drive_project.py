"""Local project contract for a captured drive, a gauge and registered neighbours."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .face_drive import FaceDrive, FaceTool
from .ir.assembly_resolve import matmul, rotate_xyz, translate
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .register_drive import RegisterDrive

POSES = ("zero", "negative", "positive", "opposite_stop")
PRIMARY = {"guide", "frame", "slide", "block", "pin", "rod", "nut", "shim"}


class Neighbour(FixedPart):
    motion: Literal["fixed", "pivot"]
    basis: Label


class PinSeat(Strict):
    member: Label
    basis: Label
    pilot_mm: Length
    major_mm: Length
    span_mm: tuple[Coordinate, Coordinate]


class DriveProject(Strict):
    drive: RegisterDrive
    tool: FaceTool
    pin_seat: PinSeat | None = None
    surrounding: dict[Label, Neighbour] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def distinct(self):
        if self.pin_seat:
            seat = self.pin_seat
            if (seat.member not in self.surrounding or self.surrounding[seat.member].motion != "pivot"
                    or seat.pilot_mm >= seat.major_mm or seat.span_mm[0] >= seat.span_mm[1]):
                raise ValueError("expected a registered pivoting pin seat")
        if self.surrounding.keys() & (PRIMARY | {"gauge"}):
            raise ValueError("occupied identity in surrounding parts")
        if self.drive.shim_part_no.casefold() == self.tool.part_no.casefold():
            raise ValueError("different trial parts need distinct drawing numbers")
        if self.tool.preserve is not None and self.tool.preserve not in self.surrounding:
            raise ValueError("unknown precision reference")
        return self

    def mounted(self, state):
        reg = self.drive.mechanism
        x, y = reg.pivot_mm
        angle = {"zero": 0., "opposite_stop": 0., "positive": reg.half_angle_deg,
                 "negative": -reg.half_angle_deg}[state]
        rotation = matmul(translate(x, y, 0.), matmul(rotate_xyz(0., 0., angle), translate(-x, -y, 0.)))
        return {k: FixedPart(part=item.part, pose=matmul(rotation, item.pose)
                             if angle and item.motion == "pivot" else item.pose)
                for k, item in self.surrounding.items()}

    def access(self, state, snapshot, axis):
        if set(snapshot["bounds_mm"]) != PRIMARY or not snapshot["readback"]:
            raise ValueError("incomplete drive snapshot")
        return FaceDrive(**self.tool.model_dump(), surrounding=self.mounted(state),
                         source=dict(file=state+".step", sha256=snapshot["sha256"]),
                         bounds_mm=snapshot["bounds_mm"], axis_mm=axis,
                         pilot_mm=self.drive.retention.pilot_mm, shaft_mm=self.drive.retention.major_mm,
                         include_step=True)

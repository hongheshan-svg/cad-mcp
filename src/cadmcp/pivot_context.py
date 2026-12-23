"""Restore the fixed surroundings of a locally revised pivot assembly."""
from pydantic import Field

from .assembly_change import Frame
from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile


class SavedPartBounds(Strict):
    source: RingFile
    configuration: Label
    world_from_part: Frame = Field(description="已核实的零件局部系到世界系的刚体变换，平移量 mm")

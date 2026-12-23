"""Trial hole-pattern board for a row of interchangeable two-pilot modules."""
import math
from typing import Literal


from .drawing_delivery import Digest, Label
from .ir.common import Strict


class BoardStep(Strict):
    file: Label
    sha256: Digest


class ModuleEnd(BoardStep):
    outward: Literal["+x", "-x", "+y", "-y", "+z", "-z"]

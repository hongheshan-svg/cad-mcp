"""Nominal Z translation of a block on a co-registered rail, in millimetres."""


from ..drawing_delivery import Digest, Label
from ..ir.common import Strict


class GuideReadback(Strict):
    structure: Label
    structure_sha256: Digest
    configuration: Label
    assembly_sha256: Digest
    interference: Label
    interference_sha256: Digest

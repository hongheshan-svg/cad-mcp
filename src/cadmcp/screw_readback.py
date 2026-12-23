"""Compare smooth screw solids to unthreaded pilot solids. Never waive clashes."""


from .ir.common import Strict
from .joint_loads import Vector
from .joint_preload import Positive, Source


class ScrewHit(Strict):
    components: tuple[Source, Source]
    volume_mm3: Positive
    centroid_mm: Vector | None = None

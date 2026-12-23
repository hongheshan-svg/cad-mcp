"""Relocate registered counterbores and mating through pilots on new stock only."""
import math

from .backed_joint import _gauge, _same
from .channel_export import _solid
from .pad_support import _boolean
from .step_pair import _volume


def _replay(body, tools, *, restore):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse

    operation = BRepAlgoAPI_Fuse if restore else BRepAlgoAPI_Cut
    for axis, diameter, low, high in tools:
        cylinder = _gauge(axis, diameter, low, high)
        op = operation(body, cylinder)
        if not op.IsDone():
            raise ValueError(f"cannot replay opening at {axis}")
        # Merge coplanar patches left by the previous pattern before a
        # translated bore overlaps them. The inverse is checked on both solids.
        op.SimplifyResult(True, True)
        after = _solid(_boolean(op))
        delta = _volume(after)-_volume(body)
        if not _same(delta if restore else -delta, math.pi*(diameter/2)**2*(high-low)):
            raise ValueError(f"opening volume mismatch at {axis}")
        body = after
    return body

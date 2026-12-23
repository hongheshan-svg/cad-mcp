"""Bounded in-memory STEP readback of an isolated, stationary two-gauge trial."""
import math

from .body_motion import _match
from .step_leaf import _measure
from .step_pair import _bounds, _volume, _write_step


class ChangedVolume(ValueError):
    """The default STEP transfer changed at least one measured volume."""


def _roundtrip(objects, *, max_bytes=8 << 20, preserve_first=None):
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound

    if len(objects) > 64:
        raise ValueError("limit a bench STEP to 64 solids")
    compound, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(compound)
    for shape in objects.values():
        builder.Add(compound, shape)
    data = _write_step(compound)
    if preserve_first is not None and len(data) <= max_bytes:
        from .step_preserve import preserve_first_solid

        data = preserve_first_solid(data, preserve_first)
    if len(data) > max_bytes:
        raise ValueError(f"bench STEP exceeds {max_bytes >> 20} MiB")
    reopened = []
    _measure(len(objects), data, _capture=reopened)
    bindings = _match(reopened, [sum(_bounds(s), ()) for s in objects.values()])
    actual = {k: reopened[i] for k, i in zip(objects, bindings, strict=True)}
    if any(not math.isclose(_volume(obj), _volume(actual[k]), abs_tol=1e-5, rel_tol=1e-6)
           for k, obj in objects.items()):
        raise ChangedVolume("changed solid volume in bench STEP")
    return actual, data

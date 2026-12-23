"""Screen paired gauges in a measured assembly with a separately verified seated rod."""
import math


from .learn.step_pair import _bounds, _mounted


def _check_bounds(solids, transform, expected):
    remaining = list(expected)
    for obj in solids:
        lo, hi = _bounds(_mounted(obj, transform[:3]))
        candidates = [r for r in remaining if math.dist(r, (*lo, *hi)) < .001]
        if not candidates:
            raise ValueError("part geometry does not match the assembly body bounds")
        remaining.remove(candidates[0])
    if remaining:
        raise ValueError("missing bodies in export")

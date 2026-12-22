"""Verify an additive STEP change against two occurrence registers in one world frame."""
import hashlib
import math

from .body_motion import _match
from .step_change import _difference
from .step_leaf import _measure
from .step_pair import _bounds


def _register(bounds):
    if not isinstance(bounds, dict) or not 1 <= len(bounds) <= 64:
        raise ValueError("expected 1 to 64 registered occurrence bounds")
    boxes = {}
    for name, box in bounds.items():
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("invalid occurrence name")
        if (not isinstance(box, (list, tuple)) or len(box) != 2
                or any(not isinstance(p, (list, tuple)) or len(p) != 3 for p in box)
                or any(type(v) not in (float, int) or not math.isfinite(v) for p in box for v in p)
                or any(a >= b for a, b in zip(*box, strict=True))):
            raise ValueError(f"invalid registered bounds for {name}")
        boxes[name] = (*box[0], *box[1])
    if len({name.casefold() for name in boxes}) != len(boxes):
        raise ValueError("ambiguous registered occurrence names")
    return boxes


def _bind(raw, boxes):
    bodies = []
    _measure(len(boxes), raw, _capture=bodies, max_count=64)
    # Reject ambiguous boxes even when the STEP tree happens to be ordered
    # like the register. The stored bounds are from a previous exact readback.
    indices = _match(bodies, boxes.values())
    placed = {}
    for name, index in zip(boxes, indices, strict=True):
        body = bodies[index]
        if math.dist(sum(_bounds(body), ()), boxes[name]) > 1e-5:
            raise ValueError(f"stale registered placement for {name}")
        placed[name] = body
    return placed


def verify_scene_extension(before: bytes, after: bytes, before_bounds: dict,
                           after_bounds: dict, additions: set[str]) -> dict:
    """Compare existing material in place. Added bodies have no prior geometry to compare."""
    if not isinstance(additions, (set, frozenset)) or not all(isinstance(d, bytes) and d for d in (before, after)):
        raise ValueError("expected two STEP byte streams and a set of added names")
    try:
        old, new = _register(before_bounds), _register(after_bounds)
        if not old.keys() <= new.keys() or new.keys()-old.keys() != additions:
            raise ValueError("removed, renamed or undeclared STEP occurrences")
        for name in old:
            if math.dist(old[name], new[name]) > 1e-5:
                raise ValueError(f"registered placement changed for {name}")
        first, second = _bind(before, old), _bind(after, new)
        for name, previous in first.items():
            if not _difference(previous, second[name])["same_solid"]:
                raise ValueError(f"changed STEP solid or placement: {name}")
    except (ArithmeticError, TypeError, RuntimeError) as exc:
        raise ValueError("could not verify the additive STEP change") from exc
    return dict(passed=True, preserved=list(old), added=[name for name in new if name in additions],
                before_sha256=hashlib.sha256(before).hexdigest(), after_sha256=hashlib.sha256(after).hexdigest(),
                scope="preserved_placed_solids_and_registered_additions")

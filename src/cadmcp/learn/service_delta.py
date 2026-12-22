"""Reopen a maintenance state against the original, world-placed components."""
import math

from ..ir.assembly_resolve import translate
from .assembly_snapshot import match_snapshot
from .step_change import _difference
from .step_pair import _bounds, _mounted, _require_solid, _volume_center


def _placed(before, removed, moved):
    # Check even the removed bodies. A coincident copy in the original state
    # cannot be distinguished by the surviving geometry after one is removed.
    initial, placed = [], {}
    for name, shape in before.items():
        if not hasattr(shape, "ShapeType"):
            raise ValueError(f"expected one original solid for {name}")
        solid = _require_solid(shape)
        volume, center = _volume_center(solid)
        lo, hi = _bounds(solid)
        for other, old, mass, box in initial:
            if (math.isclose(mass, volume, rel_tol=1e-8, abs_tol=1e-5) and math.dist(lo+hi, box) <= .001
                    and _difference(old, solid)["same_solid"]):
                raise ValueError(f"coincident original service components: {other}, {name}")
        initial.append((name, solid, volume, lo+hi))
        if name in removed:
            continue
        if name in moved:
            delta = moved[name]
            if (not isinstance(delta, (list, tuple)) or len(delta) != 3
                    or not all(type(v) in (float, int) and math.isfinite(v) for v in delta)
                    or math.hypot(*delta) <= 1e-6):
                raise ValueError(f"expected nonzero finite XYZ displacement for {name}")
            expected = [x+d for x, d in zip(center, delta, strict=True)]
            if not all(math.ulp(v) <= 1e-6 for v in expected):
                raise ValueError(f"unresolved coordinate precision for {name}")
            solid = _mounted(solid, translate(*delta)[:3], copy=False)
            actual, centroid = _volume_center(solid)
            if not math.isclose(actual, volume, rel_tol=1e-8, abs_tol=1e-5) or math.dist(centroid, expected) > 1e-6:
                raise ValueError(f"invalid translated service member: {name}")
        placed[name] = solid
    return placed


def verify_service_state(before: dict, data: bytes, *, removed: list[str],
                         moved: dict[str, tuple[float, float, float]]) -> dict:
    """Prove the final placed material only. No path or physical identity is inferred."""
    if (not isinstance(before, dict) or not 1 <= len(before) <= 64
            or not isinstance(removed, list) or not isinstance(moved, dict)
            or not isinstance(data, bytes) or not data):
        raise ValueError("expected 1..64 original components, a removal list, translations and STEP bytes")
    if (any(not isinstance(k, str) or not k or k.strip() != k for k in (*before, *removed, *moved))
            or len({k.casefold() for k in before}) != len(before) or len(set(removed)) != len(removed)
            or not (set(removed) | moved.keys()) <= before.keys() or set(removed) & moved.keys()
            or len(removed) == len(before)):
        raise ValueError("invalid or conflicting service member names, or empty remaining state")
    try:
        placed = _placed(before, set(removed), moved)
        snapshot = match_snapshot(data, placed)
    except (AttributeError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise ValueError("unable to verify service STEP state") from exc
    matches = snapshot["matches"]
    return dict(readback=True, sha256=snapshot["sha256"], solid_count=snapshot["count"],
                bounds_mm={name: matches[name]["bounds_mm"] for name in placed},
                removed=removed.copy(), moved={name: list(v) for name, v in moved.items()},
                unchanged=[name for name in placed if name not in moved],
                matches=matches, index_basis=snapshot["index_basis"],
                scope="final_placed_material_only", motion_authorized=False, production_release=False)

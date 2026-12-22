"""Bind a STEP snapshot to independently placed nominal solids, without realignment."""
import hashlib
import math

from .step_change import _difference
from .step_leaf import _measure
from .step_pair import _bounds, _require_solid, _volume


def _unique(candidates):
    """Peel forced pairs. A perfect matching without a forced row has an alternating cycle."""
    result = {}
    while candidates:
        name = min(candidates, key=lambda key: len(candidates[key]))
        choices = candidates.pop(name)
        if not choices:
            raise ValueError(f"missing or changed snapshot member at registered placement: {name}")
        if len(choices) != 1:
            raise ValueError("no unique one-to-one snapshot binding")
        index, = choices
        result[name] = index
        for other in candidates.values():
            other.discard(index)
    return result


def match_snapshot(raw: bytes, placed: dict[str, object]) -> dict:
    """Check geometry in assembly coordinates. STEP labels and configuration IDs are not inferred.

    step_index follows the one-based, volume-sorted solid index of step_leaf._measure.
    It identifies a measured body within this snapshot only, never a Part 21 entity.
    """
    if not isinstance(raw, bytes) or not raw or not isinstance(placed, dict) or not 1 <= len(placed) <= 64:
        raise ValueError("expected STEP bytes and 1 to 64 independently placed solids")
    if (any(not isinstance(name, str) or not name.strip() for name in placed)
            or len({name.strip().casefold() for name in placed}) != len(placed)):
        raise ValueError("expected distinct nonempty occurrence names")
    captured = []
    measured = _measure(len(placed), raw, _capture=captured, max_count=64)
    volumes = measured["body_volumes_mm3"]
    boxes = [_bounds(body) for body in captured]
    candidates = {}
    for name, expected in placed.items():
        if not hasattr(expected, "ShapeType"):
            raise ValueError(f"expected one solid for {name}")
        expected = _require_solid(expected)
        volume = _volume(expected)
        bounds = _bounds(expected)
        hits = set()
        for i, actual in enumerate(captured):
            # Only reject implausible candidates here. Equal mass and equal
            # extents give no evidence about the positions of internal features.
            if (not math.isclose(volume, volumes[i], rel_tol=1e-8, abs_tol=1e-5)
                    or math.dist(bounds[0]+bounds[1], boxes[i][0]+boxes[i][1]) > .001):
                continue
            if _difference(expected, actual)["same_solid"]:
                # Fail early on coincident copies, rather than comparing every
                # row of a large group of duplicates against every occurrence.
                if hits and _difference(captured[min(hits)], actual)["same_solid"]:
                    raise ValueError(f"no unique snapshot binding for coincident copies: {name}")
                hits.add(i)
        if not hits:
            raise ValueError(f"missing or changed snapshot member at registered placement: {name}")
        candidates[name] = hits
    binding = _unique(candidates)
    matches = {name: dict(step_index=i+1, bounds_mm=boxes[i], volume_mm3=volumes[i],
                          same_solid=True, added_mm3=0., removed_mm3=0.)
               for name, i in binding.items()}
    return dict(passed=True, count=len(matches), matches=matches, sha256=hashlib.sha256(raw).hexdigest(),
                index_basis="volume_sorted_one_based", scope="placed_solid_geometry")

"""Compare individual interference solids in assembly coordinates, in both operand orders."""
from __future__ import annotations

import math

from .assembly_snapshot import _unique
from .locator_walls import _items
from .step_change import _describe, _difference
from .step_pair import _overlap, _require_solid, _volume_center


def _pieces(shape):
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_SOLID, TopAbs_VERTEX
    from OCP.TopExp import TopExp_Explorer

    if (shape is None or shape.IsNull()
            or shape.ShapeType() not in (TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_SOLID)
            or TopExp_Explorer(shape, TopAbs_VERTEX, TopAbs_SOLID).More()
            or not BRepCheck_Analyzer(shape).IsValid()):
        raise ValueError("invalid overlap topology")
    pieces = []
    for solid in _items(shape, TopAbs_SOLID, "Solid"):
        if len(pieces) >= 256:
            raise ValueError("too many separate product intersections")
        row = _describe(solid)
        low, high = row.pop("bounds_mm")
        if not all(math.isfinite(x) and math.isfinite(y) and x < y for x, y in zip(low, high)):
            raise ValueError("invalid region bounds")
        row["body_box_mm"] = [list(low), list(high)]
        pieces.append((row, solid))
    return sorted(pieces, key=lambda item: (-item[0]["volume_mm3"], item[0]["centroid_mm"]))


def _consistent(volume, pieces):
    measured = math.fsum(row["volume_mm3"] for row, _ in pieces)
    return (bool(pieces) == (volume > 0)
            and math.isclose(volume, measured, rel_tol=1e-12, abs_tol=0.))


def _similar(left, right):
    return (math.isclose(left["volume_mm3"], right["volume_mm3"], rel_tol=1e-8, abs_tol=1e-6)
            and math.dist(left["centroid_mm"], right["centroid_mm"]) <= .001
            and all(math.dist(x, y) <= .001
                    for x, y in zip(left["body_box_mm"], right["body_box_mm"])))


def describe_overlap(a, b, volume, intersection) -> dict:
    """Check a step_pair._overlap result. Agreement does not establish clearance."""
    result = dict(matched=False, reason=None, volume_mm3=None, reverse_volume_mm3=None,
                  count=None, reverse_count=None, regions=[])
    stage = "input"
    try:
        for body in (a, b):
            _volume_center(_require_solid(body))
        if type(volume) not in (int, float) or not math.isfinite(volume) or volume < 0:
            raise ValueError("invalid overlap volume")
        result["volume_mm3"] = volume
        stage = "forward"
        forward = _pieces(intersection)
        result.update(count=len(forward), regions=[row for row, _ in forward])
        if not _consistent(volume, forward):
            raise ValueError("reported volume disagrees with region sum")
        stage = "reverse"
        reverse_volume, reverse_shape = _overlap(b, a)
        if not math.isfinite(reverse_volume) or reverse_volume < 0:
            raise ValueError("invalid reverse volume")
        reverse = _pieces(reverse_shape)
        result.update(reverse_volume_mm3=reverse_volume, reverse_count=len(reverse))
        if not _consistent(reverse_volume, reverse):
            raise ValueError("reported volume disagrees with region sum")
        if len(forward) != len(reverse):
            raise ValueError("different region counts")
        if not math.isclose(volume, reverse_volume, rel_tol=1e-8, abs_tol=1e-6):
            raise ValueError("different total volumes")

        # The kernel can return a different traversal order. Equal moments and
        # boxes only filter candidates, including for nested annular regions.
        candidates = {}
        for i, (row, body) in enumerate(forward):
            stage = f"region {i+1}"
            candidates[i] = {j for j, (other, part) in enumerate(reverse)
                             if _similar(row, other) and _difference(body, part)["same_solid"]}
            if not candidates[i]:
                raise ValueError("no geometrically identical reverse region")
        stage = "region binding"
        try:
            _unique(candidates)
        except ValueError as exc:
            raise ValueError("no unique one-to-one region match") from exc
        result["matched"] = True
    except ValueError as exc:
        result["reason"] = f"{stage}: {exc}"
    except Exception as exc:
        # A kernel exception must never turn an unresolved check into a pass.
        result["reason"] = f"{stage}: {type(exc).__name__}"
    return result

"""Infer an end step from a single rectangular interference in world XYZ."""
from __future__ import annotations

import math


_TOL_MM = 1e-7  # Coordinate readback tolerance, not a machining allowance.


def _number(value):
    try:
        if type(value) in (float, int) and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError("expected a finite number")


def _coordinates(values, count):
    if not isinstance(values, (list, tuple)) or len(values) != count:
        raise ValueError(f"expected {count} world coordinates")
    return [_number(v) for v in values]


def _box(values):
    box = _coordinates(values, 6)
    size = [box[i+3] - box[i] for i in range(3)]
    if any(not math.isfinite(span) or span <= _TOL_MM for span in size):
        raise ValueError("expected positive XYZ box spans above measurement precision")
    return box, size


def infer_end_relief(*, part_box_mm, interference, longitudinal_clearance_mm, depth_clearance_mm) -> dict:
    """Propose a full-width cut from the low X end and high Z face.

    Both boxes use [xmin, ymin, zmin, xmax, ymax, zmax]. Pass a confirmed
    row from an exact interference report for the intended pair. A row alone
    cannot verify report provenance, stock shape or the resulting assembly.
    """
    part, size = _box(part_box_mm)
    dx, dz = _number(longitudinal_clearance_mm), _number(depth_clearance_mm)
    if dx <= 0 or dz <= 0:
        raise ValueError("both clearances must be positive")
    if not isinstance(interference, dict) or set(interference) != {"components", "volume_mm3", "location"}:
        raise ValueError("expected one located interference row")
    pair = interference["components"]
    if (not isinstance(pair, (list, tuple)) or len(pair) != 2
            or not all(isinstance(key, str) and key.strip() for key in pair)
            or pair[0].strip().casefold() == pair[1].strip().casefold()):
        raise ValueError("expected two distinct component occurrences")
    location = interference["location"]
    if not isinstance(location, dict) or set(location) != {"body_box_mm", "centroid_mm"}:
        raise ValueError("missing interference box or centroid")
    hit, extent = _box(location["body_box_mm"])
    centroid = _coordinates(location["centroid_mm"], 3)
    volume = _number(interference["volume_mm3"])
    # A bounded solid fills a rectangular envelope only if its volume
    # matches that envelope. The centroid provides an independent check.
    if volume <= 0 or not math.isclose(volume, math.prod(extent), rel_tol=1e-9):
        raise ValueError("interference volume differs from its rectangular envelope")
    if any(abs(centroid[i] - (hit[i] + extent[i] / 2)) > _TOL_MM for i in range(3)):
        raise ValueError("interference centroid differs from the box centre")
    if any(abs(hit[i] - part[i]) > _TOL_MM for i in (0, 1, 4, 5)):
        raise ValueError("expected full Y width at the minimum X and maximum Z boundaries")
    if not part[0] < hit[3] < part[3] or not part[2] < hit[2] < part[5]:
        raise ValueError("interference must end inside the part in X and Z")
    # Measure from the part datums to the farthest observed penetration,
    # even when the coincident outer faces differ by a few floating point bits.
    lip = round(hit[3] - part[0] + dx, 9)
    depth = round(part[5] - hit[2] + dz, 9)
    remaining = round(size[2] - depth, 9)
    if size[0] - lip <= _TOL_MM or remaining <= _TOL_MM:
        raise ValueError("relief consumes the full length or thickness")
    cut = [part[0], part[1], part[5] - depth, part[0] + lip, part[4], part[5]]
    if cut[3] <= hit[3] or cut[2] >= hit[2]:
        raise ValueError("clearance is below coordinate resolution")
    return dict(lip_mm=lip, end_thickness_mm=remaining, cut_depth_mm=depth,
                cut_box_mm=cut, components=list(pair), interference_volume_mm3=volume,
                longitudinal_clearance_mm=dx, depth_clearance_mm=dz)

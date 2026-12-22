"""Screen a saved, located interference against explicit occurrence permissions."""
from __future__ import annotations

import math

from .relief import _box, _coordinates, _number


_SOURCES = {"machined", "purchased", "standard", "workpiece", "reference", "other"}


def _named(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _hold(reason):
    return dict(status="hold", candidate=None, issues=[reason], production_release=False)


def contains_box(region, box):
    """Compare two validated [min XYZ, max XYZ] boxes in the same frame."""
    # Allow only floating point noise from the metres-to-mm conversion.
    def le(a, b):
        return a <= b or a - b <= min(1e-8, 16 * math.ulp(max(1., abs(a), abs(b))))

    return all(le(region[i], box[i]) and le(box[i + 3], region[i + 3]) for i in range(3))


def select_adjustment(report, sources, regions) -> dict:
    """Return at most one named, review-only machined region, never an edit.

    sources maps exact native occurrence paths to independently established
    categories. Each region has occurrence, name and box_mm in world coordinates
    [xmin,ymin,zmin,xmax,ymax,zmax]. The caller verifies file provenance and
    must separately check the extent of any subsequent proposed cut.
    """
    if not isinstance(report, dict) or report.get("ok") is not True or report.get("method") != "exact":
        return _hold("exact_measurement_required")
    if report.get("placeholder_instances") or report.get("partial_occurrence_paths"):
        return _hold("incomplete_occurrences")
    if report.get("unconfirmed_interferences") != []:
        return _hold("unconfirmed_measurement")
    hits = report.get("interferences")
    if not isinstance(hits, list) or type(report.get("count")) is not int or report["count"] != len(hits):
        return _hold("inconsistent_count")
    if len(hits) != 1:
        return _hold("multiple_interferences" if hits else "no_interference")
    hit = hits[0]
    if not isinstance(hit, dict) or not isinstance(hit.get("location"), dict):
        return _hold("missing_location")
    location = hit["location"]
    if set(hit) != {"components", "volume_mm3", "location"} or set(location) != {"body_box_mm", "centroid_mm"}:
        return _hold("invalid_measurement")
    pair = hit["components"]
    if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or not all(map(_named, pair))
            or pair[0].casefold() == pair[1].casefold()):
        return _hold("invalid_occurrences")
    try:
        body, spans = _box(location["body_box_mm"])
        centroid = _coordinates(location["centroid_mm"], 3)
        volume = _number(hit["volume_mm3"])
    except ValueError:
        return _hold("invalid_measurement")
    envelope = math.prod(spans)
    if (not math.isfinite(envelope) or volume <= 0 or volume > envelope * (1 + 1e-9)
            or any(not body[i] < centroid[i] < body[i + 3] for i in range(3))):
        return _hold("inconsistent_geometry")

    if (not isinstance(sources, dict) or not all(map(_named, sources))
            or len({key.casefold() for key in sources}) != len(sources)
            or any(key not in sources for key in pair)
            or any(not isinstance(role, str) or role not in _SOURCES for role in sources.values())):
        return _hold("unknown_source")
    if not isinstance(regions, (tuple, list)):
        return _hold("invalid_regions")
    known, candidates = set(), []
    for region in regions:
        if not isinstance(region, dict) or set(region) != {"occurrence", "name", "box_mm"}:
            return _hold("invalid_region")
        key, name = region["occurrence"], region["name"]
        if not _named(key) or not _named(name):
            return _hold("invalid_region")
        if key not in sources:
            return _hold("unknown_source")
        if sources[key] != "machined":
            return _hold("protected_region")
        identity = key, name.casefold()
        if identity in known:
            return _hold("duplicate_region")
        known.add(identity)
        try:
            bounds, _ = _box(region["box_mm"])
        except ValueError:
            return _hold("invalid_region")
        if key in pair and contains_box(bounds, body):
            candidates.append(dict(occurrence=key, name=name, box_mm=bounds))
    if len(candidates) != 1:
        return _hold("ambiguous_candidate" if candidates else "no_candidate")
    return dict(status="candidate", candidate=candidates[0], issues=[], production_release=False)

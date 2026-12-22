"""Check the order of measured station datums along one straight flow direction."""
from __future__ import annotations

import math
from itertools import pairwise
from typing import Annotated

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from .ir.common import Label, Strict, spec_digest

_Vector = Annotated[list[float], Field(min_length=3, max_length=3)]
_point = TypeAdapter(_Vector, config=ConfigDict(strict=True, allow_inf_nan=False))


class ProcessRoute(Strict):
    """Independent process requirement. Direction and observations share a world frame."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False, revalidate_instances="always")
    basis: Label
    direction: _Vector
    stations: list[Label] = Field(min_length=2)

    @model_validator(mode="after")
    def check_route(self):
        if not any(self.direction):
            raise ValueError("flow direction must be nonzero")
        if len(set(self.stations)) != len(self.stations):
            raise ValueError("station identifiers must be unique")
        return self


def _project(start, end, unit):
    # Subtract before projection to avoid cancelling two large absolute readings.
    try:
        value = math.fsum((b - a) * u for a, b, u in zip(start, end, unit, strict=True))
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) else None


def check_process_order(route: ProcessRoute, points: dict[str, list[float]]) -> dict:
    """Check strictly increasing projections, in mm. Lateral offsets are allowed.

    This checks only the supplied datums. It does not validate the measurement
    source, motion, controls, timing, or process capability.
    """
    route = ProcessRoute.model_validate(route)
    if not isinstance(points, dict) or any(not isinstance(k, str) for k in points):
        raise ValueError("expected points keyed by station identifier")
    scale = max(map(abs, route.direction))
    scaled = [x / scale for x in route.direction]
    length = math.hypot(*scaled)
    unit = [v / length for v in scaled]

    issues = [dict(code="unexpected_station", station=k) for k in sorted(points.keys() - set(route.stations))]
    valid = {}
    for station in route.stations:
        if station not in points:
            issues.append(dict(code="missing_station", station=station))
            continue
        try:
            valid[station] = _point.validate_python(points[station])
        except (ValidationError, OverflowError):
            issues.append(dict(code="invalid_point", station=station))

    origin = next(iter(valid), None)
    projections = {}
    for station, point in valid.items():
        distance = _project(valid[origin], point, unit)
        projections[station] = distance
        if distance is None:
            issues.append(dict(code="projection_out_of_range", station=station))

    pairs = []
    for before, after in pairwise(route.stations):
        if before not in valid or after not in valid:
            continue
        a, b = valid[before], valid[after]
        step = _project(a, b, unit)
        # A translated or rotated tie may have a small positive residual. This
        # bound guards floating point arithmetic only, not measurement accuracy.
        guard = 8 * math.ulp(max(map(abs, a + b)))
        pair = dict(before=before, after=after, advance_mm=step)
        pairs.append(pair)
        if step is None:
            issues.append(dict(code="projection_out_of_range", **pair))
        elif step < -guard:
            issues.append(dict(code="out_of_order", **pair))
        elif step <= guard:
            issues.append(dict(code="coincident" if a == b else "indistinguishable_projection", **pair))

    return dict(status="hold" if issues else "review_only", passed=not issues, production_release=False,
                route_sha256=spec_digest(route.model_dump(mode="json")), direction_unit=unit,
                projection_origin=origin, projections=projections, pairs=pairs, issues=issues)

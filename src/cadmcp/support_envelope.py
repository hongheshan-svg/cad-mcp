"""Unilateral, parallel, vertical point reactions on a horizontal plane."""
from fractions import Fraction
from itertools import combinations
from math import hypot
from typing import Annotated

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict

_Coord = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e7, le=1e7)]
_Point = Annotated[list[_Coord], Field(min_length=2, max_length=2)]
_Force = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0, le=1e12)]


class VerticalCase(Strict):
    name: Label
    basis: Label
    resultant_xy_mm: _Point
    downward_n: _Force
    inactive: list[Label] = Field(default_factory=list, max_length=16)


class SupportCheck(Strict):
    contact_basis: Label
    contacts_xy_mm: dict[Label, _Point] = Field(min_length=3, max_length=16)
    cases: list[VerticalCase] = Field(min_length=1, max_length=32)


def _point(values):
    # Preserve signs at an edge, including nearly collinear triples.
    return tuple(Fraction(str(value)) for value in values)


def _cross(a, b, p):
    return (b[0]-a[0]) * (p[1]-a[1]) - (b[1]-a[1]) * (p[0]-a[0])


def _hull(points):
    def half(order):
        chain = []
        for key in order:
            while len(chain) >= 2 and _cross(points[chain[-2]], points[chain[-1]], points[key]) <= 0:
                chain.pop()
            chain.append(key)
        return chain[:-1]

    keys = sorted(points, key=points.get)
    return half(keys) + half(reversed(keys))


def _case(case, contacts):
    if len(set(case.inactive)) != len(case.inactive) or set(case.inactive) - contacts.keys():
        raise ValueError("expected unique known inactive supports")
    active = {k: xy for k, xy in contacts.items() if k not in case.inactive}
    hull = _hull(active)
    if len(hull) < 3:
        raise ValueError(f"{case.name}: require three non-collinear active points")
    p = _point(case.resultant_xy_mm)
    margins = []
    for i, j in zip(hull, hull[1:] + hull[:1]):
        a, b = active[i], active[j]
        cross = _cross(a, b, p)
        margins.append((float(cross) / hypot(b[0]-a[0], b[1]-a[1]), i, j, cross))
    distance, i, j, _ = min(margins)
    minimum = min(row[3] for row in margins)
    result = dict(**case.model_dump(), hull=hull, limiting_edge=[i, j],
                  min_signed_edge_clearance_mm=distance,
                  location="outside" if minimum < 0 else "edge" if minimum == 0 else "inside",
                  reaction_bounds_n={})
    if minimum < 0:
        return result

    # Sum of forces and two moment equations give rank three. Extrema over
    # nonnegative reactions occur at bases of at most three loaded points.
    low, high = dict.fromkeys(contacts, 1), dict.fromkeys(contacts, 0)
    for keys in combinations(active, 3):
        a, b, c = (active[k] for k in keys)
        det = _cross(a, b, c)
        if not det:
            continue
        weights = (_cross(b, c, p)/det, _cross(c, a, p)/det, _cross(a, b, p)/det)
        if min(weights) < 0:
            continue
        shares = dict(zip(keys, weights))
        for k in contacts:
            value = shares.get(k, 0)
            low[k], high[k] = min(low[k], value), max(high[k], value)
    if any(low[k] > high[k] for k in contacts):
        raise ValueError("no admissible reaction distribution")
    result["reaction_bounds_n"] = {
        k: [float(low[k])*case.downward_n, float(high[k])*case.downward_n] for k in contacts
    }
    return result


def support_envelope(request: SupportCheck) -> dict:
    points = {k: _point(v) for k, v in request.contacts_xy_mm.items()}
    if len(set(points.values())) != len(points) or len({c.name for c in request.cases}) != len(request.cases):
        raise ValueError("duplicate contact location or case name")
    return dict(ok=True, scope="static_vertical_compression_only", contact_basis=request.contact_basis,
                contacts_xy_mm=request.contacts_xy_mm, cases=[_case(c, points) for c in request.cases],
                independent_bounds=True, actual_loads_verified=False, production_release=False)

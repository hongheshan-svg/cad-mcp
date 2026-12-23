"""Reconcile a four-hole carriage drawing with explicit station envelopes."""
from fractions import Fraction
from itertools import product

from pydantic import BaseModel, ConfigDict, Field

from ..slot_layout import Length, Position


class RunnerCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")
    model: str = Field(pattern=r"\S")
    source: str = Field(pattern=r"\S")
    datum_basis: str = Field(pattern=r"\S")
    pitch_across_mm: Length
    pitch_along_mm: Length
    thread_nominal_mm: Length
    thread_callout_depth_mm: Length
    length_mm: Length
    centers_mm: dict[str, Position]


def _mm(v):
    return Fraction(str(v))


def guide_limits(axis, carriage=None):
    start, end = map(_mm, axis.required_offsets_mm)
    rail_lo, rail_hi = map(_mm, axis.rail_mm)
    block_lo, block_hi = map(_mm, axis.carriage_mm if carriage is None else carriage)
    return block_lo + min(0, start) - rail_lo, rail_hi - block_hi - max(0, end)


def reconcile_catalog(req, seats):
    catalog = req.catalog
    axes = {req.station: req.axis, **req.shared_axes}
    if set(catalog.centers_mm) != set(axes):
        raise ValueError("catalog requires one axial center for every station")
    points = {(i.xyz[0], i.xyz[1]) for i in seats.instances}
    xs, ys = (sorted({p[k] for p in points}) for k in (0, 1))
    if len(xs) != 2 or len(ys) != 2 or points != set(product(xs, ys)):
        raise ValueError("expected a rectangular four-hole interface")
    pitches = [xs[1]-xs[0], ys[1]-ys[0]]
    if any(abs(a-b) > 1e-7 for a, b in zip(pitches, (catalog.pitch_across_mm, catalog.pitch_along_mm))):
        raise ValueError("mounting pitches disagree with carriage catalog")
    if catalog.pitch_along_mm >= catalog.length_mm or seats.nominal != catalog.thread_nominal_mm:
        raise ValueError("check catalog length and mounting thread designation")
    stations = {}
    combined = {}
    for name, axis in axes.items():
        original = list(map(_mm, axis.carriage_mm))
        mid, half = _mm(catalog.centers_mm[name]), _mm(catalog.length_mm)/2
        limits = [mid-half, mid+half]
        union = [min(original[0], limits[0]), max(original[1], limits[1])]
        stations[name] = dict(model_mm=axis.carriage_mm, catalog_mm=list(map(float, limits)),
                              screening_mm=list(map(float, union)), different=original != limits,
                              model_minus_catalog_length_mm=float(original[1]-original[0]-2*half))
        combined[name] = axis.model_copy(update={"carriage_mm": list(map(float, union))})
    comparison = dict(inputs=catalog.model_dump(mode="json"), plate_pitch_mm=pitches, stations=stations,
                      supplier_confirmed=False, usable_thread_verified=False)
    primary = combined.pop(req.station)
    if req.seat_options and req.seat_options.screw:
        screw = req.seat_options.screw
        comparison["trial_thread_depth_mm"] = screw.thread_depth_mm
        comparison["trial_minus_callout_mm"] = float(_mm(screw.thread_depth_mm)-_mm(catalog.thread_callout_depth_mm))
    return req.model_copy(update=dict(axis=primary, shared_axes=combined)), comparison


def compare_end_margins(comparison, req, shift):
    for name, axis in {req.station: req.axis, **req.shared_axes}.items():
        row = comparison["stations"][name]
        bound = _mm(req.relative_position_bound_mm)
        for key in ("model", "catalog", "screening"):
            low, high = guide_limits(axis, row[key+"_mm"])
            row[key+"_margins_mm"] = [float(low-shift-bound), float(high+shift-bound)]

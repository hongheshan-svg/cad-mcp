"""Continuous clearance lower bound for a fixed outer profile entering an axial bore."""
import math
from fractions import Fraction

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .port_body import Size


class TipSegment(Strict):
    length_mm: Size
    start_radius_mm: float = Field(strict=True, ge=0, le=10000)
    end_radius_mm: float = Field(strict=True, ge=0, le=10000)


class AxialTip(Strict):
    basis: Source = Field(description="零位包围盒近端至各段的连续外包络及偏心上限依据")
    obstacle: Source
    port: Source
    max_offset_mm: float = Field(strict=True, ge=0, le=10000)
    segments: list[TipSegment] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def valid_profile(self):
        if any(not max(s.start_radius_mm, s.end_radius_mm) for s in self.segments):
            raise ValueError("empty tip segment")
        return self


def _q(x):
    return Fraction(str(x))


def _minimum(start, end, radius, slope, lo, hi, inner, shallow, deep):
    # u measures distance back from the tip. Its swept depths are
    # [shallow-u, deep-u]. Each gap is a positive part of an affine function.
    # The two axial terms cannot be positive simultaneously.
    lines = [(1, lo-deep), (-1, shallow-hi), (-slope, inner-radius+slope*start)]
    cuts = {start, end}
    for m, b in lines:
        if m and start < -b/m < end:
            cuts.add(-b/m)
    breaks = sorted(cuts)
    for a, b in zip(breaks, breaks[1:]):
        active = [(m, c) for m, c in lines if m*(a+b)/2+c > 0]
        denom = sum(m*m for m, c in active)
        if denom:
            root = -sum(m*c for m, c in active)/denom
            if a < root < b:
                cuts.add(root)
    return min((sum(max(0, m*u+c)**2 for m, c in lines), u) for u in cuts)


def tip_clearance(tip, box, ports, length, low, high, threshold):
    port = next((p for p in ports if p.name == tip.port and p.side.endswith("X")), None)
    if port is None:
        raise ValueError("tip clearance requires an axial entry")
    half = _q(length)/2
    if port.side == "+X":
        shallow, deep = half+low-box[0], half+high-box[0]
    else:
        shallow, deep = half-high+box[1], half-low+box[1]
    # Keep material at every step shoulder and beyond the drilled straight
    # portion. Ignore any extra space made by a point, chamfer or cross-hole.
    bands = []
    depth = Fraction(0)
    for band in port.bands:
        stop = depth+_q(band.length_mm)
        bands.append((depth, stop, _q(band.diameter_mm)/2))
        depth = stop
    if depth > _q(length):
        raise ValueError("axial bands exceed stock length")
    bands.append((depth, _q(length), Fraction(0)))
    offset = _q(tip.max_offset_mm)
    start = Fraction(0)
    candidates = []
    for i, segment in enumerate(tip.segments):
        span = _q(segment.length_mm)
        radius = _q(segment.start_radius_mm)
        slope = (_q(segment.end_radius_mm)-radius)/span
        for j, (lo, hi, inner) in enumerate(bands):
            gap2, u = _minimum(start, start+span, radius+offset, slope, lo, hi, inner, shallow, deep)
            candidates.append((gap2, i, j, u))
        start += span
    if start > box[1]-box[0]:
        raise ValueError("tip profile exceeds obstacle box")
    # The unknown remainder is allowed to occupy every radius.
    if start < box[1]-box[0]:
        candidates.append((max(0, start-deep)**2, len(tip.segments), 0, start))
    gap2, i, j, u = min(candidates)
    tail = i == len(tip.segments)
    return dict(obstacle=tip.obstacle, port=port.name, passed=gap2 > threshold,
                insertion_mm=[float(shallow), float(deep)], gap_lower_bound_mm=math.sqrt(gap2),
                from_tip_mm=float(u), segment_index=None if tail else i,
                band_index=None if tail or j == len(port.bands) else j,
                limiting_region="unknown_tail" if tail else "bottom" if j == len(port.bands) else "band",
                production_release=False)

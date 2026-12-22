"""Nominal hollow insert in its installed frame. All cross sections are circular."""
import math
from typing import Annotated

from pydantic import Field

from .ir.common import Strict
from .tip_approach import TipApproach


class HollowInsert(Strict):
    # Local axial position and bore diameter, linear between stations.
    bore_x_diameter_mm: list[tuple[Annotated[float, Field(ge=-100000, le=100000)],
                                   Annotated[float, Field(gt=0, le=100000)]]] = Field(min_length=2, max_length=64)
    approach: TipApproach | None = None
    reference_volume_mm3: float = Field(gt=0, le=1e15)
    basis: str = Field(min_length=1, max_length=400, pattern=r"\S")


def insert_profiles(land):
    spec = land.hollow_insert
    return profile_geometry(land.insertion_profile, spec.bore_x_diameter_mm, spec.reference_volume_mm3)


def profile_geometry(od, bore_x_diameter_mm, reference_volume_mm3=None):
    bore = [(x, d/2) for x, d in bore_x_diameter_mm]
    if (not od or od[0].start_mm != bore[0][0] or od[-1].end_mm != bore[-1][0]
            or any(a.end_mm != b.start_mm for a, b in zip(od, od[1:]))):
        raise ValueError("insert_profile_span")
    outer = []
    for band in od:
        for x in (band.start_mm, band.end_mm):
            point = (x, band.diameter_mm/2)
            if not outer or outer[-1] != point:
                outer.append(point)
    for (a, r), (b, s) in zip(bore, bore[1:]):
        if a >= b:
            raise ValueError("insert_bore_station_order")
        for band in od:
            lo, hi = max(a, band.start_mm), min(b, band.end_mm)
            if lo < hi and any(r+(s-r)*(x-a)/(b-a) >= band.diameter_mm/2 for x in (lo, hi)):
                raise ValueError("insert_wall_breakthrough")
    return integrate_profiles(outer, bore, reference_volume_mm3)


def integrate_profiles(outer, bore, reference_volume_mm3=None):
    # Integrate area and its first moment for each cylinder or conical frustum.
    volumes, moments = [], []
    for sign, points in ((1, outer), (-1, bore)):
        for (a, r), (b, s) in zip(points, points[1:]):
            k = sign*math.pi*(b-a)
            volume = k*(r*r+r*s+s*s)/3
            volumes.append(volume)
            moments.append(a*volume+k*(b-a)*(r*r+2*r*s+3*s*s)/12)
    volume = math.fsum(volumes)
    if volume <= 0 or (reference_volume_mm3 is not None and not math.isclose(
            volume, reference_volume_mm3, rel_tol=1e-7, abs_tol=1e-8)):
        raise ValueError("insert_reference_volume_mismatch")
    return dict(outer=outer, bore=bore, volume_mm3=volume, center_mm=[math.fsum(moments)/volume, 0., 0.])


def hollow_solid(profiles):
    from .learn.port_body import _cut, _turned
    from .learn.step_pair import _volume

    shape = _cut(*(_turned((0, 0, 0), (1, 0, 0), profiles[key]) for key in ("outer", "bore")))
    if not math.isclose(_volume(shape), profiles["volume_mm3"], rel_tol=1e-7, abs_tol=1e-8):
        raise ValueError("insert_solid_volume_mismatch")
    return shape

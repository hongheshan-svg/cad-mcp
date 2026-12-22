"""Conservative angular shadows of stationary boxes during an axial tool stroke."""
from math import atan2, degrees, hypot
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .ir.common import Strict

Coordinate = Annotated[float, Field(ge=-1e6, le=1e6)]
Point = tuple[Coordinate, Coordinate, Coordinate]


class StationBand(Strict):
    x_min_mm: Coordinate
    x_max_mm: Coordinate
    radius_at_min_mm: float = Field(ge=0, le=1e6)
    radius_at_max_mm: float = Field(ge=0, le=1e6)

    @model_validator(mode="after")
    def check_span(self):
        if self.x_min_mm >= self.x_max_mm or max(self.radius_at_min_mm, self.radius_at_max_mm) == 0:
            raise ValueError("invalid station profile band")
        return self


class CoaxialProfile(Strict):
    basis: str = Field(min_length=1, max_length=400, pattern=r"\S")
    bands: list[StationBand] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_continuity(self):
        if any(a.x_max_mm != b.x_min_mm for a, b in zip(self.bands, self.bands[1:])):
            raise ValueError("station profile must be contiguous in increasing station X")
        return self


class StationBox(Strict):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w .#()-]+$")
    coaxial_profile: CoaxialProfile | None = None
    low_mm: Point
    high_mm: Point

    @model_validator(mode="after")
    def valid_bounds(self):
        if any(a >= b for a, b in zip(self.low_mm, self.high_mm)):
            raise ValueError("station box has nonpositive span")
        return self


class HandleScene(Strict):
    basis: str = Field(min_length=1, max_length=400, pattern=r"\S")
    label: str = Field(default="工位试算", min_length=1, max_length=24, pattern=r"^[\w .（）()-]+$")
    origin_mm: Point
    local_x: Literal["+X", "-X"]
    boxes: list[StationBox] = Field(min_length=1, max_length=256)
    envelope_radius_mm: float | None = Field(default=None, gt=0, le=10000)
    reach_mm: float | None = Field(default=None, gt=0, le=10000)

    @model_validator(mode="after")
    def unique_boxes(self):
        if len({b.name for b in self.boxes}) != len(self.boxes):
            raise ValueError("duplicate station box name")
        return self


def _shadow(y0, y1, z0, z1):
    if y0 <= 0 <= y1 and z0 <= 0 <= z1:
        return [(0., 360.)]
    angles = sorted(degrees(atan2(z, y)) % 360 for y in (y0, y1) for z in (z0, z1))
    # A convex rectangle not containing the axis subtends less than half a turn.
    cut = max(range(4), key=lambda i: (angles[(i+1)%4]-angles[i]) % 360)
    start, end = angles[(cut+1)%4], angles[cut]
    return [(start, end)] if start <= end else [(0., end), (start, 360.)]


def _gaps(arcs):
    merged = []
    for a, b in sorted(arcs):
        if merged and a <= merged[-1][1]+1e-9:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    if not merged:
        return [[0., 360.]]
    gaps = [[u[1], v[0]] for u, v in zip(merged, merged[1:])]
    if merged[-1][1]+1e-9 < merged[0][0]+360:
        gaps.append([merged[-1][1], merged[0][0]+360])
    return gaps


def _profile_bound(box, scene, a, b):
    """Only replace a box when the declared coaxial silhouette covers the whole slice."""
    profile = box.coaxial_profile
    if not profile:
        return None
    lo, hi = max(a, box.low_mm[0]), min(b, box.high_mm[0])
    bands = profile.bands
    if lo > hi or lo < bands[0].x_min_mm or hi > bands[-1].x_max_mm:
        return None
    _, y, z = scene.origin_mm
    if (bands[0].x_min_mm < box.low_mm[0]-1e-8 or bands[-1].x_max_mm > box.high_mm[0]+1e-8
            or max(max(p.radius_at_min_mm, p.radius_at_max_mm) for p in bands)
            > min(y-box.low_mm[1], box.high_mm[1]-y, z-box.low_mm[2], box.high_mm[2]-z)+1e-8):
        raise ValueError("coaxial profile outside station box")
    bound = 0.
    for band in bands:
        u, v = band.x_min_mm, band.x_max_mm
        if u > hi or v < lo:
            continue
        for x in (max(lo, u), min(hi, v)):
            fraction = (x-u)/(v-u)
            bound = max(bound, (1-fraction)*band.radius_at_min_mm+fraction*band.radius_at_max_mm)
    return dict(name=box.name, station_x_mm=[lo, hi], max_radius_mm=bound)


def _screen(scene, x_min, x_max, inner=0):
    x, y, z = scene.origin_mm
    sign = 1 if scene.local_x == "+X" else -1
    a, b = sorted((x+sign*x_min, x+sign*x_max))
    radius = scene.envelope_radius_mm or 0
    hits, excluded, box_arcs = [], [], []
    for box in scene.boxes:
        lo, hi = box.low_mm, box.high_mm
        if lo[0] > b+1e-9 or hi[0] < a-1e-9:
            continue
        y0, y1 = lo[1]-y-radius, hi[1]-y+radius
        z0, z1 = lo[2]-z-radius, hi[2]-z+radius
        distance = hypot(max(0, y0, -y1), max(0, z0, -z1))
        if scene.reach_mm is not None and distance > scene.reach_mm+1e-9:
            continue
        arcs = _shadow(y0, y1, z0, z1)
        box_arcs.extend(arcs)
        bound = _profile_bound(box, scene, a, b) if inner else None
        if bound and bound["max_radius_mm"]+radius+1e-9 < inner:
            excluded.append(bound)
            continue
        hits.append(dict(name=box.name, distance_mm=distance, arcs_deg=arcs,
                         local_x_mm=sorted((sign*(lo[0]-x), sign*(hi[0]-x)))))
    hits.sort(key=lambda hit: hit["distance_mm"])
    gaps = _gaps([arc for hit in hits for arc in hit["arcs_deg"]])
    baseline = max((hi-lo for lo, hi in _gaps(box_arcs)), default=0)
    return dict(local_x_mm=[x_min, x_max], station_x_mm=[a, b], obstacles=hits,
                box_only_max_open_deg=baseline, inside_grip=excluded,
                open_arcs_deg=gaps, max_open_deg=max((hi-lo for lo, hi in gaps), default=0))


def handle_screen(scene, report, path):
    # Bound every tool position contained in the opposed flats, from thread entry to seating.
    a, b = report["flat_x_mm"]
    shift = path["axial_overlap_mm"]*(1 if report["approach"] == "from_high_x" else -1)
    inner = report.get("across_mm", 0)/2
    engagement = _screen(scene, a+min(0, shift), b+max(0, shift), inner)
    # Clip the seated band against boxes covering the axis for the entire entry stroke.
    windows = [[a, b]]
    for obstacle in engagement["obstacles"]:
        if obstacle["distance_mm"] != 0:
            continue
        lo, hi = obstacle["local_x_mm"]
        lo, hi = lo-max(0, shift), hi-min(0, shift)
        windows = [[start, end] for u, v in windows
                   for start, end in ((u, min(v, lo)), (max(u, hi), v)) if end-start > 1e-9]
    return dict(seated=_screen(scene, a, b, inner), engagement=engagement, grip_radius_mm=inner,
                axis_clear_windows_mm=windows, max_axis_clear_span_mm=max((v-u for u, v in windows), default=0),
                shift_mm=shift, angle_frame="station +Y toward +Z", infinite_ray=scene.reach_mm is None,
                zero_width=scene.envelope_radius_mm is None, production_release=False)


def bore_screen(scene, screen, land, rows, tolerances):
    """Recheck declared coaxial objects against each occupied bore station during engagement."""
    shift = screen["shift_mm"]
    origin = scene.origin_mm[0]
    sign = 1 if scene.local_x == "+X" else -1
    limits = {item.diameter_mm: item.plus_minus_mm for item in tolerances if item.bore == land.bore}

    def span(start, end):
        return sorted((origin+sign*(start+min(0, shift)), origin+sign*(end+max(0, shift))))

    low, high = span(land.insertion_profile[0].start_mm, land.insertion_profile[-1].end_mm)
    checks = []
    for box in scene.boxes:
        if not box.coaxial_profile:
            continue
        bands = []
        for name, _, _, start, end, d, _ in rows:
            if name != land.bore:
                continue
            a, b = span(start, end)
            if box.high_mm[0] < a or box.low_mm[0] > b:
                continue
            bound = _profile_bound(box, scene, a, b)
            gap = None if bound is None else (d-limits[d])/2-bound["max_radius_mm"]
            bands.append(dict(start_mm=start, end_mm=end, profile=bound, min_bore_radial_gap_mm=gap))
        gaps = [band["min_bore_radial_gap_mm"] for band in bands]
        insert_separated = box.high_mm[0] < low-1e-9 or box.low_mm[0] > high+1e-9
        checks.append(dict(name=box.name, bands=bands, insert_axially_separated=insert_separated,
                           min_radial_gap_mm=None if None in gaps else min(gaps, default=None),
                           production_release=False))
    return checks

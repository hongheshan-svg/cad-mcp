"""Reach and loss of leverage of a planar two-pin screw adjuster."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .ring_plate import RingFile


class PitchLink(Strict):
    mechanism: RingFile = Field(description="零位 Trunnion JSON 与摘要")
    basis: Label
    fork: Label
    seat: Label
    left_pin: FixedPart
    right_pin: FixedPart
    swivel: FixedPart
    sleeve: FixedPart
    link_rod: FixedPart
    anchor: FixedPart
    axle: FixedPart
    moving_yz_mm: tuple[Coordinate, Coordinate]
    fixed_yz_mm: tuple[Coordinate, Coordinate]
    pivot_bore_mm: Length
    anchor_clearance_bore_mm: Length
    seat_pilot_mm: Length
    seat_row_y_mm: Coordinate
    thread_basis: Label
    female_nominal_mm: Length
    male_nominal_mm: Length
    sleeve_pilot_mm: Length
    core_diameters_mm: tuple[Length, Length] = Field(description="用于验证任意转相干涉的螺母内含圆环内、外径")
    core_band_mm: tuple[Length, Length] = Field(description="从活动销沿负 Y 量取的内含圆环区间")
    rod_band_mm: tuple[Length, Length] = Field(description="固定销起沿负 Y 量取的候选外牙区间")
    engagement_mm: Length
    end_loss_mm: Length
    probes_deg: list[Coordinate] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def check(self):
        if self.fixed_yz_mm[0] <= self.moving_yz_mm[0] or self.fixed_yz_mm[1] != self.moving_yz_mm[1]:
            raise ValueError("register the unshifted screw axis along +Y")
        if self.rod_band_mm[1]-self.rod_band_mm[0] < self.engagement_mm+2*self.end_loss_mm:
            raise ValueError("insufficient external band")
        if (not self.core_diameters_mm[0] < self.core_diameters_mm[1]
                or not self.core_band_mm[0] < self.core_band_mm[1]):
            raise ValueError("invalid inscribed annulus")
        if len(set(self.probes_deg)) != len(self.probes_deg):
            raise ValueError("repeated angle")
        return self


def pose(origin, pin, anchor, angle):
    """From the moving pin toward the fixed eye, in world YZ."""
    y, z = pin[0]-origin[0], pin[1]-origin[1]
    t = math.radians(angle)
    u, v = y*math.cos(t)-z*math.sin(t), y*math.sin(t)+z*math.cos(t)
    point = [origin[0]+u, origin[1]+v]
    dy, dz = anchor[0]-point[0], anchor[1]-point[1]
    length = math.hypot(dy, dz)
    if length < 1e-6:
        raise ValueError("coincident pins have no unique direction")
    return dict(angle_deg=angle, pin_yz_mm=point, span_mm=length,
                rod_deg=math.degrees(math.atan2(dz, dy)), dspan_mm_per_rad=(v*dy-u*dz)/length)


def reach(origin, pin, anchor, travel, rod, sleeve, loss, engagement):
    """Analytic extrema and connected interval, independent of collision sampling.

    Distances along the rod increase away from the fixed eye. The nut band
    translates by L, the pin span. Shrink both ends of *each* band first.
    """
    if min(math.dist(p, origin) for p in (pin, anchor)) < 1e-6:
        raise ValueError("adjuster pivot on axis")
    a, b = rod[0]+loss, rod[1]-loss
    c, d = sleeve[0]+loss, sleeve[1]-loss
    if min(b-a, d-c) < engagement:
        raise ValueError("thread band shorter than required engagement")
    low, high = a+engagement-d, b-engagement-c
    lo, hi = travel

    def phase(p):
        return math.degrees(math.atan2(p[1]-origin[1], p[0]-origin[0]))

    base = phase(anchor)-phase(pin)
    stops = [base+180*i for i in range(-3, 4) if lo <= base+180*i <= hi]
    angles = sorted({lo, 0., hi, *stops})
    rows = [pose(origin, pin, anchor, t) for t in angles]

    def inside(t):
        return low <= pose(origin, pin, anchor, t)["span_mm"] <= high

    def edge(direction):
        # On each side of a collinear position, length is monotone.
        last = 0.
        for end in sorted((t for t in angles if direction*t > 0), key=abs):
            if not inside(end):
                for _ in range(55):
                    mid = (last+end)/2
                    if inside(mid):
                        last = mid
                    else:
                        end = mid
                break
            last = end
        return last

    band = [edge(-1), edge(1)] if inside(0.) else None
    farthest = max(p["span_mm"] for p in rows)
    return dict(dead_centres_deg=sorted(stops), critical=rows, engagement_span_mm=[low, high],
                extra_rod_band_mm=max(0., farthest-high),
                short_span_deficit_mm=max(0., low-min(p["span_mm"] for p in rows)),
                span_range_mm=[min(p["span_mm"] for p in rows), max(p["span_mm"] for p in rows)],
                engagement_from_zero_deg=band, covers_engagement=band == list(travel),
                usable_rod_mm=[a, b], usable_sleeve_mm=[c, d])


def engaged(length, report):
    a, b = report["usable_rod_mm"]
    c, d = report["usable_sleeve_mm"]
    return max(0., min(b, length+d)-max(a, length+c))

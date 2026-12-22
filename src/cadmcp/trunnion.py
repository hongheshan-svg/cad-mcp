"""Travel of a clamped telescopic tube in a two-cheek pivot bracket."""
from itertools import combinations
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .face_drive import Point
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .ring_plate import RingFile


class SlotBolt(Strict):
    basis: Label
    diameter_mm: Length
    length_mm: Length
    stack_mm: Length
    axial_pm_mm: Length
    incomplete_mm: Length
    engagement_mm: Length
    floor_mm: Length
    radial_loss_mm: Length
    radial_gap_mm: Length
    minimum_spacing_mm: Length
    per_slot: int = Field(strict=True, ge=1, le=4)

    @model_validator(mode="after")
    def validate_spacing(self):
        if self.minimum_spacing_mm < self.diameter_mm:
            raise ValueError("spacing smaller than bolt diameter")
        return self


class Trunnion(Strict):
    basis: Label
    scene: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=5, max_length=40)
    cheeks: tuple[Label, Label] = Field(description="两侧支承，按世界 X 从小到大")
    block: Label
    tube: Label
    attached: dict[Label, FixedPart] = Field(min_length=2, max_length=16)
    tube_stops: tuple[list[Label], list[Label]] = Field(description="随外管运动的限位件，按原位 Y 负端、正端分组")
    pivot_yz_mm: tuple[Coordinate, Coordinate]
    tube_xz_mm: tuple[Coordinate, Coordinate]
    tube_od_mm: Length
    pitch_radius_mm: Length
    bolt: SlotBolt
    travel_deg: tuple[Coordinate, Coordinate]
    clearance_mm: Length
    loss_mm: Length
    probe_mm: Length = Field(description="越过候选轴向端面的位置，仅用于寻找实交反例")
    angle_resolution_deg: float = Field(ge=.01, le=2., allow_inf_nan=False)
    budget: int = Field(default=300, strict=True, ge=8, le=2000)

    @model_validator(mode="after")
    def valid(self):
        known = [*self.cheeks, self.block, self.tube]
        stops = [v for group in self.tube_stops for v in group]
        if (len(set(known)) != 4 or set(known)-self.bounds_mm.keys()
                or self.bounds_mm.keys() & self.attached.keys()
                or not all(self.tube_stops) or len(stops) != len(set(stops))
                or set(stops)-self.attached.keys()):
            raise ValueError("inconsistent pivot or stop members")
        a, b = self.travel_deg
        if not -120 <= a < 0 < b <= 120:
            raise ValueError("expect travel through zero within +/-120 degrees")
        return self


def _patterns(angles, slot, pad, radius, bolt, interval):
    """Keep the same pilot indices for every angle, without loosening and re-indexing."""
    start, end = slot
    if not 0 < end-start < 360-2*pad:
        raise ValueError("ambiguous sector")
    eligible = []
    for angle in angles:
        for phase in (-360., 0., 360., 720.):
            lo, hi = start-pad-angle-phase, end+pad-angle-phase
            if lo <= 0 <= hi:
                eligible.append((angle, lo, hi))
    if len(eligible) > 16:
        raise ValueError("too many simultaneous mounting options")
    rows = []
    for group in combinations(eligible, bolt.per_slot):
        if any(2*radius*abs(math.sin(math.radians(a[0]-b[0])/2)) < bolt.minimum_spacing_mm
               for a, b in combinations(group, 2)):
            continue
        limits = [max(h[1] for h in group), min(h[2] for h in group)]
        rows.append(dict(holes_deg=[h[0] for h in group], limits_deg=limits,
                         covers=limits[0] <= interval[0] and limits[1] >= interval[1]))
    return rows


def bolt_windows(measured, bolt, interval):
    """Check the uninterrupted pilot length on both sides and the round slot ends."""
    radius = measured["pitch_radius_mm"]
    remaining = (measured["slot_width_mm"]-bolt.diameter_mm)/2-bolt.radial_gap_mm-bolt.radial_loss_mm
    if not measured["pilot_mm"] < bolt.diameter_mm or remaining <= 0 or remaining >= 2*radius:
        return dict(issues=["shank_or_slot_width"], patterns=[])
    pad = math.degrees(2*math.asin(remaining/(2*radius)))
    good, rows = [], []
    for row in measured["holes"]:
        side = int(row["side"] > 0)
        start = measured["spans_mm"][side][side]
        reach = bolt.length_mm-bolt.stack_mm-abs(start-row["mouth_x_mm"])
        engagement = reach-bolt.axial_pm_mm-bolt.incomplete_mm
        floor = row["straight_lower_mm"]-reach-bolt.axial_pm_mm
        fits = engagement >= bolt.engagement_mm and floor >= bolt.floor_mm
        rows.append(dict(angle_deg=row["angle_deg"], side=row["side"], engagement_mm=engagement,
                         floor_mm=floor, fits=fits))
    for angle in measured["holes_deg"]:
        if {r["side"] for r in rows if r["fits"] and abs(r["angle_deg"]-angle) < 1e-5} == {-1, 1}:
            good.append(angle)
    groups = [_patterns(good, arc, pad, radius, bolt, interval) for arc in measured["slots_deg"]]
    # Neighbouring sectors must not share a pilot or violate spacing.
    def choose(i, used):
        if i == len(groups):
            return []
        for candidate in groups[i]:
            angles = candidate["holes_deg"]
            if not candidate["covers"] or any(
                    2*radius*abs(math.sin(math.radians(a-b)/2)) < bolt.minimum_spacing_mm
                    for a in angles for b in used):
                continue
            tail = choose(i+1, used+angles)
            if tail is not None:
                return [angles, *tail]
        return None
    if len(groups) > 8 or math.prod(max(1, len(g)) for g in groups) > 100_000:
        raise ValueError("too many slot combinations")
    pattern = choose(0, [])
    return dict(slot_end_allowance_deg=pad, residual_mm=remaining, pilots=rows, patterns=groups,
                common_pattern_deg=pattern, issues=[] if pattern else ["no_common_hole_pattern"],
                strength_verified=False, thread_verified=False)


def bound_turn(interval, radius, required, resolution, envelope, sample):
    """Prove a connected prefix from neutral. A missed proof never counts as clearance.

    In either relative frame every point moves at most the chord for half the
    interval from the midpoint. Use the smaller of the two bounding radii.
    """
    def walk(a, b):
        if envelope(a, b) > required:
            return b, None
        mid = (a+b)/2
        width = abs(b-a)
        if width <= 6:
            gap = sample(mid)
            if gap is None:
                return a, "budget"
            if gap - 2*radius*math.sin(math.radians(width)/4) > required:
                return b, None
            if width <= resolution:
                return a, "clearance" if gap <= required else "resolution"
        end, cause = walk(a, mid)
        return (end, cause) if cause else walk(mid, b)

    # Retain explicit counterexamples independently of where the proof stops.
    for b in interval:
        if envelope(0., b) <= required:
            for t in (0., b, 2*b/3):
                if envelope(t, t) <= required:
                    sample(t)
    result = [walk(0., end) for end in interval]
    return dict(prefix_deg=[v for v, _ in result], stop=[why for _, why in result])

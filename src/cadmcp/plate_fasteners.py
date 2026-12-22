"""Direct-bearing screws on translating plates with different tapped seats."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .adjustable_plate import _corners
from .annular_support import _cap
from .drawing_delivery import Label
from .ir.common import Strict
from .ir.profile_clearance import rounded_boundary, segment_distance
from .ring_plate import RingFile, _Loss, _Size
from .slot_joint import JointDimension
from .slot_layout import _d
from .thread_fit import ThreadEnd, ThreadFit, screen_thread_fit


class PlateScrew(Strict):
    thread: ThreadEnd
    length: JointDimension = Field(description="头下到杆端，含长度偏差")
    head_diameter_max_mm: _Size
    head_height_max_mm: _Size
    bearing_outer_min_mm: _Size
    bearing_inner_max_mm: _Size = Field(description="包含根部过渡的保证承压环内径上限")
    socket_step: RingFile = Field(description="简化直肩内六角圆柱头几何样件")
    shorter_trial: bool = Field(default=False, description="仅派生同头型短杆几何试件，不表示实物可截短或有售")

    @model_validator(mode="after")
    def land(self):
        if not (self.thread.diameter_mm <= self.bearing_inner_max_mm < self.bearing_outer_min_mm
                <= self.head_diameter_max_mm):
            raise ValueError("invalid bearing ring or screw head")
        if self.thread.full_form_mm and self.thread.full_form_mm[1] > self.length.nominal_mm-self.length.error_mm:
            raise ValueError("guaranteed thread cannot extend beyond the shortest screw")
        return self


class PlateTap(Strict):
    thread: ThreadEnd
    end: Literal["blind", "through"]
    depth_loss_mm: _Loss = Field(description="直孔深度或通孔座厚减小量上限")
    max_tail_mm: _Loss = Field(default=0, description="仅通孔，最薄座背后允许的最大轴向伸出量")
    stop_reserve_mm: _Size = Field(description="盲孔底或通孔伸出终限前预留")
    required_overlap_mm: _Size
    min_side_area_mm2: _Size = Field(description="每侧单独最低几何支承面积")
    screws: list[PlateScrew] = Field(min_length=1, max_length=24)
    trial_part_no: Label | None = Field(default=None, description="仅指定拟复核的试装件，不改变筛查结果")

    @model_validator(mode="after")
    def choices(self):
        codes = {s.thread.part_no for s in self.screws}
        if len(codes) != len(self.screws) or self.trial_part_no and self.trial_part_no not in codes:
            raise ValueError("duplicate or unknown trial screw")
        if self.end == "blind" and self.max_tail_mm:
            raise ValueError("a blind pilot has no free tail space")
        return self


class PlateFasteners(Strict):
    basis: Label
    thickness_error_mm: _Loss
    edge_break_mm: _Loss = Field(description="自身孔槽口倒钝损失的单边宽度上限")
    head_gap_mm: _Loss = Field(description="头部对外边与其他开口的最低净距")
    taps: dict[Label, PlateTap]

    def check_groups(self, request, installation):
        if set(self.taps) != {t.group for t in request.tracks}:
            raise ValueError("every track needs one tapped joint")
        if sum(len(self.taps[t.group].screws)*len(t.rod_centers_mm) for t in request.tracks) > 256:
            raise ValueError("split the catalog search into smaller batches")
        for name, tap in self.taps.items():
            guide = installation.guides[name]
            straight = _d(guide.straight_depth_mm)-_d(tap.depth_loss_mm)
            if (straight <= 0 or guide.bore_diameter_mm >= tap.thread.diameter_mm or
                    tap.thread.full_form_mm and _d(tap.thread.full_form_mm[1]) > straight):
                raise ValueError("thread and guaranteed pilot dimensions disagree")


def axial(tap, screw, guide, thickness, spec):
    grip, error = _d(thickness), _d(spec.thickness_error_mm)
    if grip <= error:
        raise ValueError("positive minimum plate thickness required")
    length = _d(screw.length.nominal_mm)
    delta = _d(screw.length.error_mm)+error
    lo, hi = length-grip-delta, length-grip+delta
    straight = _d(guide.straight_depth_mm)-_d(tap.depth_loss_mm)
    stop = straight+_d(tap.max_tail_mm)
    if tap.end == "blind" and tap.thread.full_form_mm:
        # Without a proven relief, do not let the tip enter incomplete threads.
        stop = min(stop, _d(tap.thread.full_form_mm[1]))
    result = dict(projection_mm=[float(lo), float(hi)], straight_min_mm=float(straight),
                  tail_max_mm=float(max(0, hi-straight)), stop_mm=float(stop))
    if lo <= 0:
        return dict(result, issues=["short_of_seat"], pending=[], fit=None)
    fit = screen_thread_fit(ThreadFit(
        external=screw.thread, internal=tap.thread, placement_basis=spec.basis,
        insertion_mm=result["projection_mm"], stop_depth_mm=float(stop),
        stop_reserve_mm=tap.stop_reserve_mm, required_overlap_mm=tap.required_overlap_mm))
    if window := fit["axial_window_mm"]:
        low, high = _d(window[0])+grip+delta, _d(window[1])+grip-delta
        result["nominal_length_window_mm"] = [float(low), float(high)] if low <= high else []
    return dict(result, issues=fit["issues"], pending=fit["pending"], fit=fit)


def bearing_limits(request, part, track, spec):
    """Contain the whole opening in an infinite strip. Protect both sides of it."""
    holes = {h.name: h for h in part.holes}
    tracks = {t.group: t for t in request.tracks}
    hole = holes[track.group]
    corners = list(_corners(request, track))
    radial = max(math.hypot(float(a), float(b)) for a, b, _ in corners)
    offset = max(float(b) for _, b, _ in corners) if hole.slot else radial
    radius = (hole.drill+track.width_error_mm)/2+spec.edge_break_mm
    pitch = hole.slot["length"]+track.pitch_error_mm if hole.slot else 0.
    strip = radius+offset
    # The distance to a fixed set changes by at most the translation norm.
    # This lower bound holds inside the full convex hull as well as on its edges.
    shift = max(math.hypot(*v) for v in request.vertices_mm)+math.hypot(*track.rod_position_mm)
    boundary, _ = rounded_boundary(part.profile, part.thickness, ())
    distances = []
    for i, xy in enumerate(track.rod_centers_mm):
        edge, label = boundary(xy, xy)
        distances.append((edge-shift-request.outline_loss_mm, i, "outline_"+label))
        for other in part.holes:
            for j, inst in enumerate(other.instances):
                if track.group == other.name and i == j:
                    continue
                a, b, r = other.capsule(inst)
                if other.name in tracks:
                    t = tracks[other.name]
                    r += t.width_error_mm/2+math.hypot(*t.slot_position_mm)+spec.edge_break_mm
                    if other.slot:
                        r += t.pitch_error_mm/2
                else:
                    r = max(r, other.nominal/2)+request.retained_hole_loss_mm
                    if other.diameter_tolerance:
                        r += max(0., other.diameter_tolerance[1])/2
                distances.append((segment_distance(xy, xy, a, b)-r-shift, i, f"{other.name}[{j}]"))
    wall, i, obstacle = min(distances)
    return dict(half_strip_mm=strip, boundary_lower_mm=wall, limiting_axis=i, limiting_feature=obstacle,
                opening_radius_max_mm=radius, opening_pitch_max_mm=pitch, radial_offset_max_mm=radial)


def bearing_area_lower(limits, screw, side):
    """Bound total bearing separately from support on the two sides of a slot."""
    outer, inner = screw.bearing_outer_min_mm/2, screw.bearing_inner_max_mm/2
    r, pitch = limits["opening_radius_max_mm"], limits["opening_pitch_max_mm"]
    # Remove the entire maximum capsule, even where it extends past the head.
    # Its central disk always covers this smaller disk about the screw axis.
    # That disk is already excluded by the root, so do not subtract it twice.
    common = max(0., min(inner, r-limits["radial_offset_max_mm"]))
    land = math.pi*(outer**2-inner**2)
    bound = land-math.pi*(r**2-common**2)-2*r*pitch
    return max(2*side, bound-1e-9*land)


def screen_screw(spec, track, guide, head, thickness, limits, screw):
    tap = spec.taps[track.group]
    stack = axial(tap, screw, guide, thickness, spec)
    holds = stack["issues"]+stack["pending"]
    if screw.thread.diameter_mm > track.rod_max_mm:
        holds.append("rod_envelope")
    if screw.head_diameter_max_mm > 2*head.radius_mm or screw.head_height_max_mm > head.height_mm:
        holds.append("head_envelope")
    remaining = limits["boundary_lower_mm"]-screw.head_diameter_max_mm/2
    if remaining < spec.head_gap_mm:
        holds.append("head_clearance")
    strip = limits["half_strip_mm"]
    area = max(0., _cap(screw.bearing_outer_min_mm/2, strip)-_cap(screw.bearing_inner_max_mm/2, strip))
    if remaining < 0:
        area = 0.
    if area < tap.min_side_area_mm2:
        holds.append("side_support")
    total = bearing_area_lower(limits, screw, area) if remaining >= 0 else 0.
    return dict(axial=stack, head_gap_lower_mm=remaining, side_area_lower_mm2=area,
                total_area_lower_mm2=total, holds=holds)

"""Common seat checks for a spacer strip and a directly seated screw family."""
from decimal import Decimal
import math

from pydantic import Field, model_validator

from .counterbore_joint import ScrewOption, minimum_thread_overlap
from .drawing_delivery import Label
from .guided_axis import _Input
from .slot_layout import Allowance, Length


def _d(value):
    return Decimal(str(value))


class SupportStrip(_Input):
    basis: Label
    width_mm: Length
    end_mm: Length
    bevel_mm: Length
    placement_error_mm: Allowance
    flat_width_mm: Length = Field(description="全排连续支承面以孔排为中心可用的最小宽度")
    flat_end_mm: Length = Field(description="各站两端从最外孔中心至平面边缘的距离下限")
    plate_bore_mm: Length = Field(description="仅改变上层安装板孔，隔条沿用原隔套孔径")


class AnchorCheck(_Input):
    basis: Label
    major_mm: Length
    seat_bore_mm: Length
    head_land_od_mm: Length = Field(description="头下有效支承外径下限，不是六角对角尺寸")
    head_envelope_mm: Length
    radial_loss_mm: Allowance
    grip_error_mm: Allowance
    thread_depth_mm: Length
    thread_error_mm: Allowance
    pilot_depth_mm: Length
    pilot_error_mm: Allowance
    tap_entry_loss_mm: Allowance
    tap_end_loss_mm: Allowance
    min_overlap_mm: Length
    min_bottom_mm: Allowance
    options: list[ScrewOption] = Field(min_length=1, max_length=48)
    max_compression_N: Length | None = Field(default=None, description="已计入预紧及外载的单钉最大压紧力，缺失留空")

    @model_validator(mode="after")
    def valid(self):
        if self.thread_depth_mm <= self.thread_error_mm or self.pilot_depth_mm <= self.pilot_error_mm:
            raise ValueError("nonpositive lower depth")
        if self.head_land_od_mm > self.head_envelope_mm:
            raise ValueError("bearing face exceeds head envelope")
        if len({s.code for s in self.options}) != len(self.options):
            raise ValueError("duplicate screw option")
        return self


def strip_lands(q, height, spacing, corner):
    strip = q.strip
    half = strip.width_mm/2
    foot = half-strip.bevel_mm
    error = strip.placement_error_mm
    width = min(strip.flat_width_mm, *(site.bearing_limit_mm for site in q.sites))
    return dict(flat_side=width/2-foot-error, flat_end=strip.flat_end_mm-strip.end_mm-error,
                plate_end=q.margin_mm-strip.end_mm-error, plate_side=q.margin_mm-half-error,
                foot_wall=foot-q.anchor_clearance_mm/2-q.min_wall_mm,
                end_wall=strip.end_mm-q.anchor_clearance_mm/2-q.min_wall_mm,
                bevel_height=height-strip.bevel_mm-q.min_wall_mm,
                row_web=spacing-max(q.anchor_clearance_mm, strip.plate_bore_mm)-q.min_wall_mm,
                corner=corner-strip.end_mm-error-q.min_wall_mm)


def _annulus(outer, inner):
    if outer <= inner:
        return 0.
    return math.pi*(outer**2-inner**2)/4


def _option(q, check, screw, grip, tap, pilot, common):
    length, error = _d(screw.length_mm), _d(screw.length_error_mm)
    g, dg = _d(grip), _d(check.grip_error_mm)
    lo, hi = length-error-g-dg, length+error-g+dg
    overlap = minimum_thread_overlap(check, screw, g, tap)
    margins = dict(min_projection=lo-_d(q.min_engagement_mm), max_projection=_d(q.max_penetration_mm)-hi,
                   pilot=pilot-hi-_d(check.min_bottom_mm), tap=tap-hi-_d(check.min_bottom_mm),
                   complete_threads=overlap-_d(check.min_overlap_mm),
                   runout=g-dg-_d(screw.full_start_mm))
    failures = list(common["failures"])
    failures.extend(k for k, margin in margins.items() if margin < 0)
    plate = common["plate_bore_mm"]
    root = screw.root_mm
    relief = None
    if root is None:
        failures.append("unknown_head_root")
    else:
        relief = (_d(plate)-_d(root))/2-_d(check.radial_loss_mm)
        if relief <= 0:
            failures.append("underhead_clearance")
    return dict(code=screw.code, length_mm=screw.length_mm, projection_mm=[float(lo), float(hi)],
                thread_overlap_mm=float(overlap), underhead_margin_mm=None if relief is None else float(relief),
                margins_mm={k: float(v) for k, v in margins.items()}, failures=failures)


def screen_anchors(q, sites, spacing):
    c = q.anchor
    if not c:
        return None
    plate = q.strip.plate_bore_mm if q.strip else q.anchor_clearance_mm
    delta = c.radial_loss_mm
    tip = _d(c.thread_depth_mm)-_d(c.thread_error_mm)
    pilot = _d(c.pilot_depth_mm)-_d(c.pilot_error_mm)
    failures = []
    if _d(c.thread_depth_mm)+_d(c.thread_error_mm) > pilot:
        failures.append("tap_beyond_pilot")
    if min(plate, q.anchor_clearance_mm, c.seat_bore_mm) <= c.major_mm+2*delta:
        failures.append("shank_clearance")
    if min(spacing/2, q.margin_mm) <= c.head_envelope_mm/2+delta:
        failures.append("head_envelope")
    # Credit only a concentric disk for each screw. Neighbouring disks cannot overlap.
    land = min(q.strip.width_mm-2*q.strip.bevel_mm, 2*q.strip.end_mm, spacing) if q.strip else q.spacer_od_mm
    loss = delta + (q.strip.placement_error_mm if q.strip else 0.)
    areas = dict(head=_annulus(c.head_land_od_mm, plate+2*delta),
                 support=_annulus(land-2*loss, max(plate, q.anchor_clearance_mm, c.seat_bore_mm)+2*loss))
    if min(areas.values()) <= 0:
        failures.append("no_annular_land")
    common = dict(plate_bore_mm=plate, failures=failures, local_disk_areas_mm2=areas,
                  mean_pressure_MPa={k: c.max_compression_N/a if c.max_compression_N and a else None
                                     for k, a in areas.items()})
    passed = {s.code for s in c.options}
    for site in sites:
        options = [_option(q, c, s, site["grip_mm"], tip, pilot, common) for s in c.options]
        site["anchor_checks"] = options
        passed.intersection_update(row["code"] for row in options if not row["failures"])
    return dict(common, shared_codes=sorted(passed), strength_verified=False)

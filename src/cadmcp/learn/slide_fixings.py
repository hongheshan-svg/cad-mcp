"""Screen one common M3 envelope for the arm and carriage, without assuming block threads."""
from __future__ import annotations

import math
from decimal import Decimal

from pydantic import Field, model_validator

from ..bore_web import counterbore_webs
from ..counterbore_joint import CounterboreJoint, ScrewScreen, _screen
from ..drawing_delivery import Label
from ..ir.resolve import resolve_part
from ..rules import check_part, summarize
from .guide_retainer import GuideScrew, socket_screw_part
from .tripod import Distance


class SlideFixings(ScrewScreen):
    """One common candidate for the two joints. No purchase or strength approval."""
    part_no: Label = Field(description="本次试验量规代号，禁止直接作为订货号")
    head_min_diameter_mm: Distance
    socket_flats_mm: Distance
    socket_depth_mm: Distance
    minimum_bearing_mm: Distance
    block_min_projection_mm: Distance
    block_depth_error_mm: float = Field(ge=0, le=10, allow_inf_nan=False, strict=True)
    clearances_mm: list[Distance] = Field(min_length=1, max_length=8)
    block_seat_depths_mm: list[Distance] = Field(min_length=1, max_length=8)
    trial_code: Label | None = None

    @model_validator(mode="after")
    def compatible(self):
        if (self.major_mm != 3 or self.pitch_mm != .5 or not 3 < self.head_min_diameter_mm <= self.head_diameter_mm
                or self.socket_depth_mm >= self.head_height_mm
                or self.socket_flats_mm*2/math.sqrt(3) >= self.head_min_diameter_mm
                or any(not 3 < d < 6 for d in self.clearances_mm)
                or any(d > 5.2 for d in self.block_seat_depths_mm)):
            raise ValueError("expected an M3 coarse socket envelope and a reduced or original Ø6 seat")
        if self.trial_code and not any(o.code == self.trial_code for o in self.options):
            raise ValueError("unknown trial code")
        return self


def _d(value):
    return Decimal(str(value))


def screen_fixings(study, arm, plate, pattern):
    """Explore smaller recess depths only. The previous full recess is a conservative web bound."""
    request = study.fixings
    seat, tap = resolve_part(plate).holes
    (top,) = resolve_part(arm).holes
    if (len(top.instances) != 2 or len(seat.instances) != 4 or len(tap.instances) != 2
            or top.cbore[0] != seat.cbore[0] or tap.nominal != request.major_mm):
        raise ValueError("unsupported slide joint")
    arm_web = top.depth - top.cbore[1]
    sites = [dict(plate="Arm", tap="Plate", entry_mm=i.xyz, inward=[0, 1, 0],
                  drill_diameter_mm=tap.drill, drill_depth_mm=tap.depth, web_mm=arm_web,
                  seat_diameter_mm=top.cbore[0], seat_depth_mm=top.cbore[1]) for i in tap.instances]
    payload = request.model_dump(include=set(ScrewScreen.model_fields))
    rows = []
    result = dict(basis=request.basis, block_thread_verified=False, geometry_only=True, purchase_authorized=False,
                  production_release=False, quantity=6, options=rows, selected=None,
                  pending=["root_and_hole_limits", "block_thread_and_fit", "preload", "strength",
                           "retention", "tool_access", "cost"])
    for clearance in sorted(set(request.clearances_mm)):
        group = CounterboreJoint(**payload, tap_type="blind", thread_depth_mm=tap.thread_depth,
                                 sites=[dict(site, clearance_diameter_mm=clearance) for site in sites])
        bearing = (_d(request.head_min_diameter_mm)-_d(clearance))/2-_d(request.radial_allowance_mm)
        for option in group.options:
            upper = _screen(group, option)
            for depth in sorted(set(request.block_seat_depths_mm), reverse=True):
                grip = _d(seat.depth)-_d(depth)
                error = _d(request.grip_error_mm)+_d(option.length_error_mm)
                projection = _d(option.length_mm)-grip
                bottom = _d(pattern["bore_depth_mm"])-_d(request.block_depth_error_mm)-projection-error
                cover = _d(depth)-_d(request.head_height_mm)-_d(request.recess_allowance_mm)
                failures = ["arm:"+k for k in upper["failures"]]
                if option.root_mm is None:
                    failures.append("unknown_root")
                elif option.root_mm >= request.head_min_diameter_mm:
                    failures.append("root_reaches_head")
                if bearing < _d(request.minimum_bearing_mm):
                    failures.append("bearing")
                if _d(arm_web)-_d(request.grip_error_mm) < _d(study.minimum_web_mm):
                    failures.append("arm_web")
                if grip-_d(request.grip_error_mm) < max(_d(study.minimum_web_mm), _d(request.min_web_mm),
                                                        _d(option.full_start_mm)):
                    failures.append("block_web")
                if cover < _d(request.min_head_cover_mm):
                    failures.append("block_head")
                if projection-error < _d(request.block_min_projection_mm):
                    failures.append("block_reach")
                if bottom <= 0 or bottom < _d(request.min_tip_reserve_mm):
                    failures.append("block_bottom")
                rows.append(dict(code=option.code, length_mm=option.length_mm, clearance_mm=clearance,
                                 length_error_mm=option.length_error_mm, root_mm=option.root_mm,
                                 block_seat_depth_mm=depth, bearing_mm=float(bearing), arm=upper,
                                 block_projection_min_mm=float(projection-error),
                                 block_projection_max_mm=float(projection+error), block_reserve_mm=float(bottom),
                                 block_cover_mm=float(cover), failures=failures))
    # Never use price or input order to break a tie among unverified alternatives.
    valid = [i for i, row in enumerate(rows) if not row["failures"]
             and (not request.trial_code or row["code"] == request.trial_code)]
    if len(valid) != 1:
        return dict(result, reason="ambiguous_geometry" if valid else "fixing_conflict"), None
    selected, = valid
    row = rows[selected]
    arm.features[-1].size = plate.features[0].size = row["clearance_mm"]
    plate.features[0].counterbore.depth = row["block_seat_depth_mm"]
    walls = counterbore_webs(resolve_part(plate))
    if len(walls) != 8 or min(w["wall_mm"] for w in walls) < study.minimum_web_mm:
        return dict(result, reason="unresolved_web"), None
    screw = GuideScrew(model=request.prefix, material=request.gauge_material, part_no=request.part_no,
                       thread="M3", pitch_mm=request.pitch_mm, length_mm=row["length_mm"],
                       socket_depth_mm=request.socket_depth_mm, socket_flats_mm=request.socket_flats_mm,
                       basis=request.basis)
    part = socket_screw_part(screw, request.head_diameter_mm, request.head_height_mm)
    checks = summarize(check_part(resolve_part(part)))
    if not checks["passed"]:
        return dict(result, reason="screw_checks", checks=checks), None
    result.update(selected=selected, reason="trial_only", checks=checks, representation="smooth_major_diameter",
                  part=part.model_dump(mode="json", exclude_none=True))
    return result, part


def place_fixings(components, arm, plate, screw):
    """Use actual clearance-hole entries and shoulder depths in the two known mounting frames."""
    positions = {c["id"]: c["place"] for c in components}
    head = screw.parameters["HeadH"]
    for member, part, angles, screw_angles in (("Arm", arm, [180, 0, 0], [180, 0, 0]),
                                              ("Plate", plate, [-90, 0, 180], [-90, 0, 0])):
        place = positions[member]
        if place["rotate"] != angles:
            raise ValueError("unexpected slide orientation")
        x, y, z = place["offset"]
        seat = resolve_part(part).holes[0]
        for index, instance in enumerate(seat.instances, 1):
            u, v, w = instance.xyz
            offset = ([x+u, y-v, z-w-seat.cbore[1]+head] if member == "Arm"
                      else [x-u, y-w+seat.cbore[1]-head, z-v])
            components.append(dict(id=f"{member}Bolt{index}", source="part:"+screw.name,
                                   place=dict(mode="fixed", rotate=screw_angles, offset=offset)))

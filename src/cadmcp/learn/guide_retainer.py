"""Geometry-only screening of through screws and two tapped underside strips."""
from __future__ import annotations

import math

from pydantic import Field, model_validator

from ..drawing_delivery import Label
from ..ir import PartSpec
from ..ir.common import Strict
from ..standards import COARSE_PITCH, METRIC
from .orientation_ports import Allowance
from .tripod import Distance


class GuideScrew(Strict):
    """One full-thread socket head sample. Shaft and pilot are smooth envelopes."""

    basis: Label
    model: str = Field(pattern="^[a-zA-Z][a-zA-Z0-9_-]{0,49}$")
    part_no: Label
    material: Label
    thread: str
    pitch_mm: Distance
    length_mm: Distance
    socket_flats_mm: Distance
    socket_depth_mm: Distance


class GuideRetainer(Strict):
    basis: Label
    model: str = Field(pattern="^[a-zA-Z][a-zA-Z0-9_-]{0,49}$")
    part_no: Label
    title: Label
    material: Label
    strip_width_mm: Distance
    strip_length_mm: Distance
    strip_thickness_mm: Distance
    rear_space_mm: Distance
    thread: str
    full_thread_lengths_mm: list[Distance] = Field(min_length=1, max_length=32)
    head_diameters_mm: tuple[Distance, Distance]
    head_height_max_mm: Distance
    passage_mm: Distance
    passage_error_mm: Allowance
    radial_error_mm: Allowance
    stack_error_mm: Allowance
    thread_loss_mm: Allowance
    minimum_engagement_mm: Distance
    minimum_wall_mm: Distance
    minimum_bearing_mm: Distance
    screw: GuideScrew | None = None

    @model_validator(mode="after")
    def limits(self):
        if self.thread not in METRIC or self.head_diameters_mm[0] > self.head_diameters_mm[1]:
            raise ValueError("require a supported coarse thread and ordered head limits")
        if self.passage_error_mm >= self.passage_mm:
            raise ValueError("invalid guide passage limits")
        if screw := self.screw:
            if (screw.thread != self.thread or screw.pitch_mm != COARSE_PITCH[int(self.thread[1:])]
                    or screw.length_mm not in self.full_thread_lengths_mm):
                raise ValueError("trial screw must match tapped thread, pitch and candidate length")
            if (screw.socket_depth_mm >= self.head_height_max_mm
                    or 2*screw.socket_flats_mm/math.sqrt(3) >= self.head_diameters_mm[0]):
                raise ValueError("hex socket reaches head boundary")
        return self


def screen_retainer(g, fit, task):
    """Input allowances must include tolerances of the entire respective stack."""
    r = g.retainer
    thread = float(r.thread[1:])
    low, high = r.passage_mm-r.passage_error_mm, r.passage_mm+r.passage_error_mm
    error, axial = r.radial_error_mm, r.stack_error_mm
    bearing = min((r.head_diameters_mm[0]-high)/2-error,
                  (fit["guide_mm"][0]-r.head_diameters_mm[1])/2-error)
    wall = (fit["stem_mm"][0]-high)/2-error
    throat = (low-thread)/2-error
    recess = task["base_thickness_mm"]-g.stem_length_mm-axial
    head = r.head_diameters_mm[1]/2+error+g.radial_float_mm
    void = high/2*math.hypot(1, fit["maximum_slope"])+error+g.radial_float_mm
    y = g.y_range_mm[0]
    edge = min(r.strip_width_mm, r.strip_length_mm-2*y)/2-error
    under = r.rear_space_mm-r.strip_thickness_mm-axial
    failures = []
    if edge < max(thread/2+r.minimum_wall_mm, fit["bore_mm"][1]/2+r.minimum_bearing_mm):
        failures.append("strip_edge")
    if bearing < r.minimum_bearing_mm or head > fit["outer_radius_mm"]:
        failures.append("head_bearing")
    if (fit["guide_mm"][0]-fit["bore_mm"][1])/2-g.radial_float_mm < r.minimum_bearing_mm:
        failures.append("shoulder_bearing")
    if wall < r.minimum_wall_mm or void >= fit["core_radius_mm"]:
        failures.append("sleeve_wall")
    if throat <= 1e-9:
        failures.append("shank_clearance")
    if recess <= 1e-9:
        failures.append("tail_bottoms")
    if under < 0:
        failures.append("rear_space")
    grip = task["base_thickness_mm"]+task["pad_height_mm"]+g.projection_above_support_mm
    options = []
    for length in sorted(set(r.full_thread_lengths_mm)):
        engaged = max(0., min(length-grip, r.strip_thickness_mm)-axial-r.thread_loss_mm)
        behind = r.strip_thickness_mm-(length-grip)-axial
        issues = []
        if engaged < r.minimum_engagement_mm:
            issues.append("engagement")
        if behind <= 1e-9:
            issues.append("tip_protrusion")
        options.append(dict(length_mm=length, engagement_min_mm=engaged,
                            tip_recess_min_mm=behind, rejected_by=issues))
    selected = next((o["length_mm"] for o in options if not o["rejected_by"]), None)
    if selected is None:
        failures.append("no_length")
    elif r.screw and r.screw.length_mm != selected:
        failures.append("screw_length_mismatch")
    return dict(rejected_by=failures, grip_mm=grip, options=options, shank_clearance_mm=throat,
                selected_length_mm=selected if not failures else None, thread=r.thread, quantity=4,
                bearing_margin_mm=bearing, sleeve_wall_mm=wall, tail_recess_mm=recess,
                rear_margin_mm=under, void_radius_mm=void, head_radius_mm=head,
                entry_height_mm=fit["maximum_height_mm"]+r.head_height_max_mm+axial,
                strip_half_width_mm=r.strip_width_mm/2+error,
                strip_half_length_mm=r.strip_length_mm/2+error,
                screws_modelled=False, preload_verified=False, retention_verified=False,
                service_access_verified=False, production_release=False)


def guide_screw_part(r):
    """Head outer face at local Z=0, smooth major-diameter shaft towards +Z."""
    return socket_screw_part(r.screw, r.head_diameters_mm[1], r.head_height_max_mm)


def socket_screw_part(s: GuideScrew, head_diameter, head_height):
    """Shared smooth envelope for a socket screw. Thread and root are not modelled."""
    from ..socket_trial import _hexagon

    return PartSpec(
        name=s.model, part_no=s.part_no, title=f"{s.thread}×{s.length_mm:g}螺钉试装件",
        material=s.material, category="standard",
        properties={"ReviewStatus": "HOLD 光杆包络，禁止投产", "Source": s.basis},
        parameters=dict(HeadD=head_diameter, HeadH=head_height,
                        MajorD=float(s.thread[1:]), Length=s.length_mm, SocketDepth=s.socket_depth_mm),
        base=dict(type="extrude", profile=dict(shape="circle", diameter="HeadD"), thickness="HeadH"),
        features=[dict(feature="pocket", name="Hex", face="bottom", profile=_hexagon(s.socket_flats_mm),
                       depth="SocketDepth"),
                  dict(feature="boss", name="Shank", face="top",
                       profile=dict(shape="circle", diameter="MajorD"), height="Length")])


def strip_clear(x, half_x, half_y, keepouts, spacing, result):
    """Both strips span +/-Y. Reserve the passage through each sensing port."""
    w, h = result["strip_half_width_mm"], result["strip_half_length_mm"]
    if x+w > half_x or h > half_y or 2*(x-w) < spacing:
        return False
    return all(math.hypot(max(0., abs(abs(u)-x)-w), max(0., abs(v)-h)) >= radius+spacing
               for (u, v), radius in keepouts)

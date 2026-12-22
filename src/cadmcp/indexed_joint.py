"""Two-sided through-bolt screening for a pair of adjustable slots (mm)."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .ring_plate import _Offer
from .selection_order import Priorities, shortlist
from .slot_layout import Allowance, Length, Position
from .through_fastening import End


class SideRoom(_Input):
    radial_mm: Length = Field(description="两孔全调角、装拆全路径最小自由半径，不含另一紧固件")
    axial_mm: Length = Field(description="从板外表面或阀外座面起算的最小轴向空间")


class Neighbor(_Input):
    co_rotates: bool = Field(description="与阀刚性同转。其余邻件必须提供全工况固定包络")
    low_mm: list[Position] = Field(min_length=3, max_length=3)
    high_mm: list[Position] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def positive(self):
        if any(a >= b for a, b in zip(self.low_mm, self.high_mm, strict=True)):
            raise ValueError("each neighbour must enclose a positive volume")
        return self


class StationRoom(_Input):
    plate: SideRoom
    valve: SideRoom
    neighbors: dict[Label, Neighbor] = Field(default_factory=dict, max_length=128, description=(
        "邻件零位包络，XY 沿用首座孔基准，Z=0 是板阀接合面，+Z 指向板侧。含定位误差，不含板、阀和这两组紧固件"))


class BoltOption(_Offer):
    head_on: Literal["plate", "valve"]
    length_mm: Length
    length_error_mm: Allowance
    first_full_max_mm: Allowance
    tip_loss_max_mm: Allowance


class IndexedJoint(_Input):
    basis: Label
    cost_basis: Label
    interface_confirmed: bool = Field(description="实际夹持厚度、平座、孔径和装拆空间已核实")
    thread_confirmed: bool = Field(description="同一规格族的螺杆、螺母牙型和有效牙已配核")
    valve_grip_mm: Length = Field(description="阀两安装座面之间的距离，不能直接用外包宽度代替")
    valve_grip_error_mm: Allowance
    valve_opening_max_mm: Length = Field(description="含入口倒角的最大开口直径")
    valve_land_min_mm: Length = Field(description="每孔完整支承平面最小外径")
    plate_thickness_error_mm: Allowance
    plate_edge_loss_mm: Allowance
    washer_thickness_mm: Length
    washer_thickness_error_mm: Allowance
    washer_bore_min_mm: Length
    washer_bore_max_mm: Length
    washer_relief_max_mm: Length = Field(description="含倒角的垫圈内侧非承压区最大直径")
    washer_runout_mm: Allowance = Field(description="垫圈内外圆最大附加径向偏心")
    shank_min_mm: Length = Field(description="垫圈所在截面限制偏移的最小有效直径，螺纹段另核")
    head: End
    nut: End
    nut_thread_loss_mm: Allowance
    min_full_thread_mm: Length
    min_tail_mm: Allowance
    max_tail_mm: Length
    socket_depth_mm: Length = Field(description="螺母套筒容纳外露尾端的净深")
    min_band_mm: Length
    tool_gap_mm: Allowance
    rooms: dict[Label, StationRoom] = Field(min_length=1, max_length=128)
    options: dict[Label, BoltOption] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def limits(self):
        if not self.washer_bore_min_mm <= self.washer_bore_max_mm <= self.washer_relief_max_mm:
            raise ValueError("invalid washer bore and relief")
        if (self.min_tail_mm > self.max_tail_mm or self.valve_grip_error_mm >= self.valve_grip_mm
                or self.washer_thickness_error_mm >= self.washer_thickness_mm):
            raise ValueError("invalid projection or thickness interval")
        for end in (self.head, self.nut):
            if (not end.relief_max_mm < end.bearing_min_mm <= end.diameter_max_mm
                    or end.height_error_mm >= end.height_mm):
                raise ValueError("invalid bearing or height limits")
        if any(k.length_error_mm >= k.length_mm for k in self.options.values()):
            raise ValueError("invalid under-head length")
        return self


def _segment(r, d):
    """Area on one side of a chord at distance d from the centre."""
    if r <= d:
        return 0.
    return r*r*math.acos(d/r) - d*math.sqrt(r*r-d*d)


def _bounds(q, t):
    # End poses alone miss coordinate extrema when an arc straddles a cardinal axis.
    u, v = q.pivot_mm
    x, y = t["home_mm"]
    a = math.atan2(y-v, x-u)
    half = math.radians(q.half_angle_deg)
    angles = [a-half, a+half] + [k*math.pi/2 for k in range(-3, 4) if a-half <= k*math.pi/2 <= a+half]
    xs = [u+t["radius_mm"]*math.cos(b) for b in angles]
    ys = [v+t["radius_mm"]*math.sin(b) for b in angles]
    return min(xs), max(xs), min(ys), max(ys)


def _float_mm(j):
    return max(0., (j.washer_bore_max_mm-j.shank_min_mm)/2) + j.washer_runout_mm


def washer_limits(q):
    j = q.fastening
    play = _float_mm(j)
    return (j.washer_relief_max_mm/2 + play, q.washer_land_min_mm/2 - play,
            q.washer_od_max_mm/2 + play)


def required_stock(q, tracks, cx):
    """Bound actual centres instead of adding washer float to the shifted chord."""
    j = q.fastening
    land = washer_limits(q)[2] + j.plate_edge_loss_mm + q.position_loss_mm + q.gap_mm
    bounds = [_bounds(q, t) for t in tracks]
    return (max(max(cx-left, right-cx) for left, right, _, _ in bounds) + land,
            max(high for _, _, _, high in bounds) + land)


def _washer(q, j, tracks, size):
    play = _float_mm(j)
    inner, outer, envelope = washer_limits(q)
    cx = sum(t["home_mm"][0] for t in tracks)/2
    width = size["width_mm"] + q.width_error_mm
    rows = []
    for i, t in enumerate(tracks):
        left, right, low, high = _bounds(q, t)
        edge = min(size["arm_half_mm"]+left-cx, size["arm_half_mm"]+cx-right,
                   low-q.mount.margin_mm, size["arm_top_mm"]-high) - j.plate_edge_loss_mm
        other = [pt[0] for pt in tracks[1-i]["end_centers_mm"]]
        web = (min(other)-right if i == 0 else left-max(other)) - (width+q.length_error_mm)/2
        web -= q.position_loss_mm
        offset = t["transverse_mm"] + q.position_loss_mm
        # An infinite strip removes at least as much material as the actual slot.
        # This annulus about the screw is covered for every allowed washer offset.
        d = width/2 + offset
        lip = outer-max(d, inner)
        clearance = min(edge, web) - envelope - q.position_loss_mm
        area = 2*max(0., _segment(outer, d) - _segment(inner, d)) if clearance >= 0 else 0.
        # Opposite side of the plate: only count the annulus guaranteed
        # on the device face, clipped to the already verified plate region.
        face_outer = min(outer, j.valve_land_min_mm/2-q.position_loss_mm)
        face_inner = j.valve_opening_max_mm/2+q.position_loss_mm
        face_area = 2*max(0., _segment(face_outer, d)-_segment(face_inner, d)) if clearance >= 0 else 0.
        rows.append(dict(slot=i+1, edge_gap_mm=edge-envelope-q.position_loss_mm,
                         neighbor_slot_gap_mm=web-envelope-q.position_loss_mm,
                         lip_mm=lip, supported_area_lower_mm2=area, device_area_lower_mm2=face_area))
    return dict(play_mm=play, inner_radius_mm=inner, outer_radius_mm=outer, envelope_mm=envelope, tracks=rows)


def _corridors(q, tracks):
    """Check each declared straight-access cylinder over the whole indexing arc."""
    j = q.fastening
    rows = []
    for site, room in j.rooms.items():
        if not room.neighbors:
            continue
        for face, space, z, error, sign in (
                ("plate", room.plate, q.mount.thickness_mm, j.plate_thickness_error_mm, 1),
                ("valve", room.valve, -j.valve_grip_mm, j.valve_grip_error_mm, -1)):
            zmin, zmax = sorted((z, z+sign*space.axial_mm))
            for i, track in enumerate(tracks, 1):
                bounds = _bounds(q, track)
                x, y = track["home_mm"]
                gaps = {}
                for name, box in room.neighbors.items():
                    # A rigid neighbour is stationary in the rotating frame.
                    left, right, low, high = (x, x, y, y) if box.co_rotates else bounds
                    a, b = box.low_mm, box.high_mm
                    radial = math.hypot(max(a[0]-right, left-b[0], 0.), max(a[1]-high, low-b[1], 0.))
                    axial = max(a[2]-zmax-error, zmin-error-b[2], 0.)
                    gaps[name] = math.hypot(max(0., radial-space.radial_mm), axial)
                rows.append(dict(station=site, face=face, slot=i, checked=len(gaps),
                                 nearest=min(gaps, key=gaps.get), gap_lower_mm=min(gaps.values()),
                                 unresolved=[name for name, gap in gaps.items() if gap <= 1e-9]))
    return rows


def _check(q, j, washer, k):
    low = q.mount.thickness_mm+j.valve_grip_mm+j.washer_thickness_mm
    err = j.plate_thickness_error_mm+j.valve_grip_error_mm+j.washer_thickness_error_mm
    high, low = low+err, low-err
    nut_min, nut_max = j.nut.height_mm-j.nut.height_error_mm, j.nut.height_mm+j.nut.height_error_mm
    need = max(j.min_tail_mm, k.tip_loss_max_mm)
    length_min = high+nut_max+need+k.length_error_mm
    length_max = low+nut_min+min(j.max_tail_mm, j.socket_depth_mm-j.tool_gap_mm)-k.length_error_mm
    short = k.length_mm-k.length_error_mm-high-nut_max
    long = k.length_mm+k.length_error_mm-low-nut_min
    full = nut_min-j.nut_thread_loss_mm
    margins = dict(short=short-need, long=j.max_tail_mm-long, socket=j.socket_depth_mm-long-j.tool_gap_mm,
                   thread_start=low-k.first_full_max_mm, complete_thread=full-j.min_full_thread_mm,
                   washer_passage=(j.washer_bore_min_mm-q.shank_max_mm)/2-q.gap_mm,
                   lip=min(t["lip_mm"] for t in washer["tracks"])-q.lip_mm,
                   plate_edge=min(t["edge_gap_mm"] for t in washer["tracks"])-q.gap_mm,
                   adjacent_slot=min(t["neighbor_slot_gap_mm"] for t in washer["tracks"])-q.gap_mm)
    sides = {}
    for side in ("plate", "valve"):
        head = k.head_on == side
        e = j.head if head else j.nut
        on_plate = side == "plate"
        offset = q.position_loss_mm
        inner = max(e.relief_max_mm/2, washer["inner_radius_mm"] if on_plate else j.valve_opening_max_mm/2+offset)
        outer = min(e.bearing_min_mm/2, washer["outer_radius_mm"] if on_plate else j.valve_land_min_mm/2-offset)
        margins[side+"_band"] = outer-inner-j.min_band_mm
        hardware = max(e.diameter_max_mm/2, washer["envelope_mm"] if on_plate else 0.)+offset
        radius = max(hardware, e.tool_diameter_mm/2+offset)
        margins[side+"_neighbor"] = q.mount.hole_pitch_mm-radius-hardware-j.tool_gap_mm
        # Move one tool at a time, retaining the other installed fastener.
        # Withdrawal of the nut starts beyond the longest exposed screw end.
        base = e.height_mm+e.height_error_mm+e.extra_axial_mm
        if on_plate:
            base += j.washer_thickness_mm+j.washer_thickness_error_mm
        travel = base+(k.length_mm+k.length_error_mm if head else max(0., k.length_mm+k.length_error_mm-low))
        axial = {}
        radial = {}
        for site, room in j.rooms.items():
            space = getattr(room, side)
            radial[site] = space.radial_mm-radius-j.tool_gap_mm
            axial[site] = space.axial_mm-travel-j.tool_gap_mm
            limit = space.axial_mm-j.tool_gap_mm-base-k.length_error_mm
            length_max = min(length_max, limit if head else limit+low)
        margins[side+"_axial"] = min(axial.values())
        margins[side+"_radial"] = min(radial.values())
        sides[side] = dict(end="head" if head else "nut", band_mm=outer-inner,
                           bearing_area_lower_mm2=math.pi*max(0., outer**2-inner**2),
                           radius_mm=radius, depth_mm=travel, radial_margin_mm=radial, axial_margin_mm=axial)
    return dict(stack_mm=[low, high], tail_mm=[short, long], usable_nut_thread_mm=full,
                length_interval_mm=[length_min, length_max], sides=sides, margins_mm=margins,
                issues=[name for name, margin in margins.items() if margin < -1e-9])


def evaluate_joint(q, tracks, size, corridors):
    j = q.fastening
    washer = _washer(q, j, tracks, size)
    uncertain = any(r["unresolved"] for r in corridors)
    rows, scores = {}, {}
    for name, k in j.options.items():
        row = rows[name] = _check(q, j, washer, k)
        row["safety"] = k.safety
        if uncertain:
            row["issues"].append("unverified_access_envelope")
        if not row["issues"] and k.safety == "pass" and j.interface_confirmed and j.thread_confirmed:
            scores[name] = Priorities(k.residual_risk, k.total_cost_minor,
                                      k.manufacturing_difficulty, k.installation_difficulty)
    return dict(status="hold", washer=washer, options=rows, count=2*len(j.rooms), corridors=corridors,
                unchecked_stations=[site for site, room in j.rooms.items() if not room.neighbors],
                geometry_only=[name for name, r in rows.items() if not r["issues"]],
                review=shortlist(scores, cost_field="total_cost_minor"),
                production_release=False, purchase_authorized=False)


def fit_joint(q, tracks, size):
    return evaluate_joint(q, tracks, size, _corridors(q, tracks))

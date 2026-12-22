"""Opposed blind joints on a post, one recessed and one proud. Trial only."""
import math
from decimal import Decimal
from itertools import product

from pydantic import Field, model_validator

from .counterbore_joint import ScrewOption, minimum_thread_overlap
from .drawing_delivery import Label
from .ir.common import Strict
from .post_preload import PostPreload, qualify_group
from .slot_layout import Allowance, Length
from .standards import clearance, counterbore, ext_thread


def _d(value):
    return Decimal(str(value))


class SeatChoice(Strict):
    depth_mm: Length
    pair_cost: Allowance = Field(description="本套两处沉孔合计成本，与螺钉同币种，含刀具、装夹和检查")


class PostOption(ScrewOption):
    pack_size: int = Field(default=1, strict=True, ge=1, le=1000000, description="每包件数，单价按件，整包采购")
    available_packs: int | None = Field(default=None, strict=True, ge=0, description="可选的同批可供包数上限")


class SocketTrial(Strict):
    material: Label = Field(description="试装材料，密度和附件质量另核")
    across_flats_mm: Length
    depth_mm: Length


class PostScrews(Strict):
    preload: PostPreload | None = None
    solid: SocketTrial | None = Field(None, description="增加简化内六角标准件，以公称杆径保留攻牙底孔内的重叠")
    basis: Label = Field(description="同规格粗牙内六角，无垫圈。说明目录、偏差、完整牙、支承、工艺、价格和附件质量依据")
    thread: Label
    driver_radius_mm: Length = Field(description="直入工具含偏心和偏差的包络半径")
    driver_reach_mm: Length = Field(description="头顶至工具粗段的可用长度下界，不含手柄")
    head_diameter_mm: Length
    head_height_mm: Length
    radial_allowance_mm: Allowance
    recess_allowance_mm: Allowance
    min_head_cover_mm: Allowance
    min_web_mm: Length
    grip_error_mm: Allowance = Field(description="上下两端夹持厚度双向偏差上界，底板含沉孔深度偏差")
    thread_depth_error_mm: Allowance
    pilot_depth_error_mm: Allowance
    tap_entry_loss_mm: Allowance
    tap_end_loss_mm: Allowance
    min_overlap_mm: Length
    min_tip_reserve_mm: Length
    seats: list[SeatChoice] = Field(min_length=1, max_length=12)
    options: list[PostOption] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def distinct(self):
        if self.solid and (self.solid.depth_mm >= self.head_height_mm
                           or self.solid.across_flats_mm*2 >= self.head_diameter_mm*3**.5):
            raise ValueError("socket must remain inside the screw head")
        if self.preload and not {p.screw_code for p in self.preload.processes} <= {o.code for o in self.options}:
            raise ValueError("post process references unknown screw code")
        ids = {o.code.strip().casefold() for o in self.options}
        if len(ids) != len(self.options) or len({s.depth_mm for s in self.seats}) != len(self.seats):
            raise ValueError("unique codes and seat depths required")
        if any(o.unit_cost is None or o.root_mm is None for o in self.options):
            raise ValueError("supply cost and root envelope for every screw")
        return self


def _group(spec, grip, depth=None):
    req = spec.post_screws
    return screw_group(req, grip, depth, spec.thread_depth_mm, spec.pilot_depth_mm)


def screw_group(req, grip, depth, thread_depth, pilot_depth, *, through=False):
    major, pitch, *_ = ext_thread(req.thread)
    bore = _d(clearance(req.thread))
    head = _d(req.head_diameter_mm)
    radial = _d(req.radial_allowance_mm)
    tap = _d(thread_depth)-_d(req.thread_depth_error_mm)
    pilot = _d(pilot_depth)-_d(req.pilot_depth_error_mm)
    g = _d(req.grip_error_mm)
    common = []
    if grip-g < _d(req.min_web_mm):
        common.append("thin_web")
    if not through and _d(thread_depth)+_d(req.thread_depth_error_mm) > pilot:
        common.append("thread_beyond_pilot")
    if (head-bore)/2 <= radial:
        common.append("head_bearing")
    if depth is not None:
        seat = _d(counterbore(req.thread)[0])
        if depth-_d(req.head_height_mm)+_d(req.recess_allowance_mm) > _d(req.driver_reach_mm):
            common.append("driver_reach")
        if 2*_d(req.driver_radius_mm) >= seat:
            common.append("driver_wall")
        if (seat-head)/2 <= radial:
            common.append("head_wall")
        if depth-_d(req.head_height_mm)-_d(req.recess_allowance_mm) < _d(req.min_head_cover_mm):
            common.append("head_cover")
    rows = []
    for screw in req.options:
        issues = common.copy()
        if not _d(major) <= _d(screw.root_mm) < bore-2*radial:
            issues.append("root_clearance")
        lo = _d(screw.length_mm)-_d(screw.length_error_mm)-grip-g
        hi = _d(screw.length_mm)+_d(screw.length_error_mm)-grip+g
        if hi >= pilot:
            issues.append("pilot_bottom")
        if tap-hi < _d(req.min_tip_reserve_mm):
            issues.append("thread_reserve")
        if grip-g < _d(screw.full_start_mm):
            issues.append("runout")
        overlap = minimum_thread_overlap(req, screw, grip, tap)
        if overlap < _d(req.min_overlap_mm):
            issues.append("insufficient_overlap")
        rows.append(dict(code=screw.code, length_mm=screw.length_mm, issues=issues,
                         projection_mm=[float(lo), float(hi)], overlap_mm=float(overlap),
                         pitch_spans=float(overlap/_d(pitch)), thread_reserve_mm=float(tap-hi),
                         straight_reserve_mm=float(pilot-hi)))
    return dict(grip_mm=float(grip), min_web_mm=float(grip-g), options=rows)


def _lot(req, seat, i, j, sets, count):
    total = _d(seat.pair_cost)*sets*(count//2)
    lines = []
    # Sum both ends before rounding so a common length can share a pack.
    for index in dict.fromkeys((i, j)):
        row = req.options[index]
        need = count*sets*((i, j).count(index))
        packs = (need+row.pack_size-1)//row.pack_size
        if row.available_packs is not None and packs > row.available_packs:
            return None, []
        quantity = packs*row.pack_size
        subtotal = quantity*_d(row.unit_cost)
        total += subtotal
        lines.append(dict(code=row.code, length_mm=row.length_mm, required=need, packs=packs, quantity=quantity,
                          surplus=quantity-need, cost=float(subtotal), supply_known=row.available_packs is not None))
    return total, lines


def select_post_screws(spec, layout, sets, *, envelope=None):
    """Preserve both interfaces. Compare only the variable cost of the two joints."""
    req = spec.post_screws
    count = len(spec.post_rows)*2
    arm = _group(spec, _d(layout["arm_size_mm"][2]))
    if envelope:
        if envelope["issues"]:
            return dict(issues=list(envelope["issues"]), selected=None, strength_verified=False,
                        purchase_authorized=False, production_release=False)
        qualify_group(req.preload, envelope, arm, "top", 0.)
    seats = []
    stock_rejections = weight_rejections = 0
    masses = {}
    if req.solid:
        from .materials import density
        from .row_payload import _mass

        # Charge the full head and shank before socket cutting. The material
        # library supplies nominal density, not a certified mass limit.
        rho = density(req.solid.material)
        major = ext_thread(req.thread)[0]
        for screw in req.options:
            volume = math.pi/4*(req.head_diameter_mm**2*req.head_height_mm
                                + major**2*(screw.length_mm+screw.length_error_mm))
            masses[screw.code] = _mass(volume, rho, 0)
    best = None
    chosen = None
    for seat in req.seats:
        depth = _d(seat.depth_mm)
        shoe = _group(spec, _d(layout["shoe_size_mm"][2])-depth, depth)
        if envelope:
            qualify_group(req.preload, envelope, shoe, "bottom", seat.depth_mm)
        seats.append(dict(depth_mm=seat.depth_mm, **shoe))
        for (i, low), (j, high) in product(enumerate(shoe["options"]), enumerate(arm["options"])):
            if low["issues"] or high["issues"]:
                continue
            if masses:
                mass = count*(masses[low["code"]]+masses[high["code"]])
                if mass > _d(spec.hardware_upper_kg):
                    weight_rejections += 1
                    continue
            cost, lines = _lot(req, seat, i, j, sets, count)
            if cost is None:
                stock_rejections += 1
                continue
            if envelope:
                assembly_cost = sum(_d(item["process"]["process_cost"]) for item in (low, high))*count*sets
                cost += assembly_cost
            rank = (cost, depth, i != j, i, j)
            if best is not None and rank >= best:
                continue
            best = rank
            chosen = dict(depth_mm=seat.depth_mm, total_variable_cost=float(cost), quantity_per_end=count,
                          set_count=sets, supply=lines, machining_cost=float(_d(seat.pair_cost)*sets*(count//2)),
                          bottom=low, top=high, bottom_grip_mm=shoe["grip_mm"], top_grip_mm=arm["grip_mm"],
                          top_in_bottom=shoe["options"][j], bottom_in_top=arm["options"][i],
                          separate_bins=i != j)
            if envelope:
                chosen["assembly_cost"] = float(assembly_cost)
            if masses:
                chosen["nominal_blank_kg"] = float(mass)
    return dict(top=arm, seats=seats, selected=chosen, stock_rejections=stock_rejections,
                weight_rejections=weight_rejections,
                issues=[] if chosen else ["no_post_screw_pair"],
                strength_verified=False, purchase_authorized=False, production_release=False)


def _wall_end(rings, name, at, diameter, direction):
    tol = 1e-5
    (_, _, wall), = [row for row in rings[name]
                     if math.dist(row[0], at) < tol and abs(row[1]-diameter) < tol]
    (end, size, other), = [row for row in rings[name] if row[2]["edges"] == wall.get("opposite")]
    length = (end[2]-at[2])*direction
    if (length <= 0 or math.dist(end[:2], at[:2]) > tol or abs(size-diameter) > tol
            or wall["edges"] != other.get("opposite") or abs(wall["length_mm"]-length) > tol):
        raise ValueError("post clearance must have continuous axial walls")
    return end, length


def _tool_path(req, option, frames, bodies, fasteners, seat, grip, depth, sign):
    from .ir.assembly_resolve import apply
    from .learn.step_access import _cylinder
    from .learn.step_pair import _common

    tol = 1e-5
    withdrawal = option["length_mm"]+depth
    radius = req.head_diameter_mm/2+req.radial_allowance_mm
    axis = (0., 0., sign)
    gauges = dict(head=_cylinder(seat, axis, radius, 0., withdrawal+req.head_height_mm),
                  rod=_cylinder(seat, axis, ext_thread(req.thread)[0]/2+req.radial_allowance_mm,
                                -grip, withdrawal),
                  driver=_cylinder(seat, axis, req.driver_radius_mm, req.head_height_mm,
                                   req.head_height_mm+req.driver_reach_mm+withdrawal))
    # Only the screw moving with this tool is absent from its swept path.
    own = [k for k in fasteners or () if math.dist(
        apply(frames[k], (0, 0, req.head_height_mm)), seat) < tol]
    if fasteners and len(own) != 1:
        raise ValueError("expected a single seated fastener per pilot")
    blocked = []
    for tool, gauge in gauges.items():
        for part, solid in bodies.items():
            if part in own:
                continue
            volume = _common(gauge, solid)
            if not math.isfinite(volume) or abs(volume) > 1e-6:
                blocked.append([tool, part])
    return withdrawal, blocked


def inspect_post_stack(raw, frames, bodies, spec, selected, *, fasteners=None):
    """Measure continuous walls in the assembled frame, then sweep a stepped axial gauge."""
    from .ir.assembly_resolve import apply
    from .learn.step_scene import _local_geometry
    from .standards import tap_drill

    tol = 1e-5
    req = spec.post_screws
    rings = {}
    for name in ("BridgePost", "BridgeShoe", "BridgeArm"):
        rims, walls = _local_geometry(raw[name])
        rings[name] = [(apply(frames[name], point), 2*r, wall)
                       for (point, _, r), wall in zip(rims, walls, strict=True)]

    sites = []
    for point, diameter, wall in rings["BridgePost"]:
        pilot = wall.get("pilot")
        if (not pilot or abs(diameter-tap_drill(spec.post_thread)) > tol
                or abs(pilot["straight_depth_mm"]-spec.pilot_depth_mm) > tol):
            raise ValueError("missing straight post pilot")
        inward = apply(frames["BridgePost"], tuple(a+b for a, b in
                        zip(pilot["rim_center_mm"], pilot["inward"], strict=True)))
        bottom = inward[2] > point[2]
        sign, key, plate = (-1, "bottom", "BridgeShoe") if bottom else (1, "top", "BridgeArm")
        if abs(inward[2]-point[2]+sign) > tol:
            raise ValueError("post pilot orientation")
        seat, grip = _wall_end(rings, plate, point, clearance(spec.post_thread), sign)
        depth = 0.
        if bottom:
            _, depth = _wall_end(rings, plate, seat, counterbore(spec.post_thread)[0], sign)
        if (abs(grip-selected[key+"_grip_mm"]) > tol
                or bottom and abs(depth-selected["depth_mm"]) > tol):
            raise ValueError("measured post grip does not match the chosen screw")
        # Sweep the shank only up to the tap entry. The threaded volume
        # inside the post is neither a collision test nor proof of a thread.
        option = selected[key]
        withdrawal, blocked = _tool_path(req, option, frames, bodies, fasteners, seat, grip, depth, sign)
        sites.append(dict(end=key, entry_mm=point, seat_mm=seat, grip_mm=grip, depth_mm=depth,
                          straight_pilot_mm=pilot["straight_depth_mm"], code=option["code"],
                          nominal_projection_mm=option["length_mm"]-grip,
                          withdrawal_mm=withdrawal, blocked=blocked))
    count = selected["quantity_per_end"]
    if len(sites) != 2*count or sum(row["end"] == "bottom" for row in sites) != count:
        raise ValueError("wrong number of screws at post ends")
    return dict(sites=sites, matched=all(not s["blocked"] for s in sites), thread_verified=False,
                slide_present=False, full_installation_verified=False, production_release=False)

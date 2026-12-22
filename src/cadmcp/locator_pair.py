"""Register two parallel plates by two locating holes and independent fasteners."""
from decimal import Decimal
from itertools import permutations
import math

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .counterbore_joint import ScrewOption, minimum_thread_overlap
from .ir import PartSpec
from .ir.resolve import resolve_part
from .locator_paths import bore_path_checker
from .slot_layout import Allowance, Length, _d


class LocatorLimits(BaseModel):
    """Finished pin diameters and absolute pitch deviations in mm."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    pin_min_mm: float = Field(gt=0)
    pin_max_mm: float = Field(gt=0)
    installed_pin_pitch_error_mm: float = Field(ge=0)
    moving_bore_pitch_error_mm: float = Field(ge=0)

    @model_validator(mode="after")
    def ordered(self):
        if self.pin_min_mm > self.pin_max_mm:
            raise ValueError("pin_min_mm exceeds pin_max_mm")
        return self


class ThroughLengths(BaseModel):
    """Independent axial bounds for one family of directly seated screws."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    major_mm: Length
    grip_error_mm: Allowance
    support_error_mm: Allowance
    tap_entry_loss_mm: Allowance
    tap_end_loss_mm: Allowance
    min_overlap_mm: Length
    min_tip_reserve_mm: Allowance
    options: list[ScrewOption] = Field(min_length=1, max_length=48)

    @model_validator(mode="after")
    def distinct(self):
        if len({o.code.strip().casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate screw option")
        return self


def _lengths(req, grips, thickness):
    # Intersect all axes, retaining the same grip within each overlap calculation.
    tap = _d(thickness) - _d(req.support_error_mm)
    grips = [_d(g) for g in grips]
    shortest = min(grips) - _d(req.grip_error_mm)
    longest = max(grips) + _d(req.grip_error_mm)
    if min(tap, shortest) <= 0:
        raise ValueError("nonpositive lower grip or support thickness")
    entry, end, target = map(_d, (req.tap_entry_loss_mm, req.tap_end_loss_mm, req.min_overlap_mm))
    reserve = _d(req.min_tip_reserve_mm)
    results = []
    for o in req.options:
        length, error, start, tip = map(_d, (o.length_mm, o.length_error_mm, o.full_start_mm, o.tip_loss_mm))
        shared = min(minimum_thread_overlap(req, o, grip, tap) for grip in grips)
        remaining = tap + shortest - length - error
        issues = []
        if shared < target:
            issues.append("insufficient_overlap")
        if remaining < reserve:
            issues.append("exit_reserve")
        if start > shortest:
            issues.append("runout_at_entry")
        # Valid only for this option's runout, length tolerance and tip geometry.
        lower = longest + entry + target + tip + error
        upper = shortest + tap - reserve - error
        window = None
        if start <= shortest and tap-entry-end >= target and lower <= upper:
            window = [float(lower), float(upper)]
        results.append(dict(code=o.code, length_mm=o.length_mm, overlap_min_mm=float(shared),
                            exit_reserve_min_mm=float(remaining), runout_margin_mm=float(shortest-start),
                            length_bounds_mm=window, issues=issues))
    return dict(options=results, axial_candidates=[r["code"] for r in results if not r["issues"]],
                production_release=False)


class SlotHardware(BaseModel):
    """Direct-seated screws. All sizes and allowances in mm."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    basis: str = Field(min_length=1, max_length=512)
    shank_max_mm: Length
    head_max_mm: Length
    head_height_max_mm: Length
    tool_max_mm: Length
    center_error_mm: Allowance
    wall_error_mm: Allowance
    depth_error_mm: Allowance
    under_head_length_mm: Length | None = None
    through_lengths: ThroughLengths | None = None

    @model_validator(mode="after")
    def check_head(self):
        if self.through_lengths and self.under_head_length_mm is not None:
            raise ValueError("choose a nominal length or through length screening")
        if self.head_max_mm <= self.shank_max_mm or not self.basis.strip():
            raise ValueError("require a wider head and a stated source or trial assumption")
        return self


class SlotWitness(BaseModel):
    """Taps on the underside component, rigidly located relative to the moving plate."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    base_slots: str
    support: PartSpec
    support_taps: str
    support_origin_mm: tuple[float, float, float]  # in moving plate coordinates
    support_rotation_deg: float  # about +Z
    hardware: SlotHardware | None = None


def _seats(base, slots):
    """Match the actual slot floor, not similarly named pockets on another face."""
    found = []
    for slot in slots.instances:
        candidates = []
        for pocket in base.pockets:
            profile = pocket["profile"]
            if (pocket["face"] != "top" or pocket["through"] or profile.shape != "slot"
                    or pocket["at"] is not None):
                continue
            data = profile.data
            if (math.dist(data["center"], slot.xyz[:2]) <= 1e-7
                    and abs(math.remainder(data["angle"]-slots.slot["angle"], 180)) <= 1e-7
                    and abs(base.bbox.zmax-pocket["depth"]-slot.xyz[2]) <= 1e-7
                    and data["width"] > slots.slot["width"]
                    and data["length"] >= slots.slot["width"]+slots.slot["length"]):
                candidates.append((pocket["name"], data["width"], data["length"]-data["width"], pocket["depth"]))
        found.append(candidates[0] if len(candidates) == 1 else None)
    return found


def _installation(rows, seats, slots, slots_bottom, support, taps, direction, hardware):
    dx, dy = direction
    limits = []
    issues = []
    intervals = []
    for row in rows:
        index, = row["slot_indices"]
        seat = seats[index]
        if seat is None:
            return dict(status="unresolved_recess", slot_index=index)
        name, width, pitch, depth = seat
        slot = slots.instances[index]
        x, y = row["axis_mm"]
        rx, ry = x-slot.xyz[0], y-slot.xyz[1]
        axial, cross = rx*dx+ry*dy, rx*dy-ry*dx
        distance = math.hypot(cross, max(0., abs(axial)-pitch/2))
        grip = slot.xyz[2]-slots_bottom
        item = dict(recess=name, diameter_at_contact_mm=width-2*distance, flush_height_mm=depth,
                    nominal_grip_mm=grip, transverse_offset_mm=abs(cross), slot_width_mm=slots.slot["width"])
        if taps.through:
            item["flush_tip_length_mm"] = grip+support.thickness
        limits.append(item)
        if not hardware:
            continue
        hw = hardware
        if hw.under_head_length_mm is not None:
            item["nominal_reach_mm"] = hw.under_head_length_mm-grip
            if item["nominal_reach_mm"] <= 1e-7:
                issues.append("no_nominal_reach")
            if taps.through:
                item["nominal_tip_projection_mm"] = hw.under_head_length_mm-item["flush_tip_length_mm"]
        if hw.head_max_mm <= slots.slot["width"]:
            issues.append("insufficient_head_span")
        item["head_setback_min_mm"] = depth-hw.depth_error_mm-hw.head_height_max_mm
        if item["head_setback_min_mm"] < -1e-7:
            issues.append("head_above_surface")
        # The bit passes down the recess while the other screw heads stay installed.
        for kind, w, length, diameter in (
                ("shank", slots.slot["width"], slots.slot["length"], hw.shank_max_mm),
                ("head", width, pitch, hw.head_max_mm), ("tool", width, pitch, hw.tool_max_mm)):
            slack = (w-diameter)/2-hw.center_error_mm-hw.wall_error_mm
            margin = slack-math.hypot(cross, max(0., abs(axial)-length/2))
            item[kind+"_margin_mm"] = margin
            if margin <= 1e-7:
                issues.append(kind+"_wall")
                continue
            reach = length/2 + math.sqrt((slack-cross)*(slack+cross))
            intervals.append((-reach-axial, reach-axial))

    spacing = min((math.dist(a["axis_mm"], b["axis_mm"]) for a, b in permutations(rows, 2)), default=None)
    result = dict(recesses=limits, min_spacing_mm=spacing, status="envelope_only")
    if hardware:
        hw = hardware
        if hw.through_lengths:
            result["axial"] = _lengths(hw.through_lengths, [a["nominal_grip_mm"] for a in limits], support.thickness)
        if spacing is not None:
            gap = spacing-2*hw.center_error_mm-(hw.head_max_mm+max(hw.head_max_mm, hw.tool_max_mm))/2
            result["neighbor_margin_mm"] = gap
            if gap <= 1e-7:
                issues.append("adjacent_head")
        result.update(basis=hw.basis, issues=sorted(set(issues)),
                      status="conflict" if issues else "local_clearance",
                      travel_bounds_mm=None if issues else [max(i[0] for i in intervals), min(i[1] for i in intervals)])
    return result


def _slot_witness(base, moving, witness):
    support = resolve_part(witness.support)
    if any(p.base_type != "extrude" for p in (base, moving, support)):
        raise ValueError("slot witness requires parallel extruded plates")
    slots = next((h for h in base.holes if h.name == witness.base_slots), None)
    taps = next((h for h in support.holes if h.name == witness.support_taps), None)
    if (not slots or not slots.slot or not slots.through or slots.face != "top"
            or not 1 <= len(slots.instances) <= 128):
        raise ValueError("expected 1..128 through slots on top of base")
    if not taps or taps.type != "tapped" or taps.face != "top" or not 1 <= len(taps.instances) <= 32:
        raise ValueError("expected 1..32 top taps on support")
    if any(abs(i.xyz[2]-support.bbox.zmax) > 1e-7 for i in taps.instances):
        raise ValueError("support taps must open on the upper contact plane")
    x, y, z = witness.support_origin_mm
    angle = math.radians(witness.support_rotation_deg)
    c, s = math.cos(angle), math.sin(angle)
    axes = [(x+c*u-s*v, y+s*u+c*v) for u, v, _ in (i.xyz for i in taps.instances)]
    if any(math.dist(a, b) < taps.nominal for a, b in permutations(axes, 2)):
        raise ValueError("overlapping support screw shanks")
    gaps = [base.bbox.zmin - (base.bbox.zmax-moving.bbox.zmin + z + i.xyz[2]) for i in taps.instances]
    tilt = math.radians(slots.slot["angle"])
    dx, dy = math.cos(tilt), math.sin(tilt)
    half = slots.slot["length"]/2
    slack = (slots.slot["width"]-taps.nominal)/2

    seats = _seats(base, slots)
    if witness.hardware and witness.hardware.shank_max_mm < taps.nominal:
        raise ValueError("shank envelope must cover nominal thread diameter")

    if witness.hardware and witness.hardware.through_lengths:
        req = witness.hardware.through_lengths
        if not taps.through or req.major_mm != taps.nominal:
            raise ValueError("through lengths require matching through taps")
        if req.grip_error_mm < witness.hardware.depth_error_mm:
            raise ValueError("grip error must include recess depth error")

    def check(cosine, sine, tx, ty):
        rows = []
        intervals = []
        for (u, v), gap in zip(axes, gaps):
            px, py = tx+cosine*u-sine*v, ty+sine*u+cosine*v
            margins = []
            for slot in slots.instances:
                rx, ry = px-slot.xyz[0], py-slot.xyz[1]
                along = max(-half, min(half, rx*dx+ry*dy))
                margins.append(slack-math.hypot(rx-along*dx, ry-along*dy))
            hits = [i for i, margin in enumerate(margins) if margin > 1e-7]
            if len(hits) == 1:
                # The permitted center locus is a capsule eroded by the shank radius.
                slot = slots.instances[hits[0]]
                rx, ry = px-slot.xyz[0], py-slot.xyz[1]
                start = rx*dx+ry*dy
                cross = rx*dy-ry*dx
                reach = half + math.sqrt(max(0., slack**2-cross**2))
                intervals.append((-reach-start, reach-start))
            rows.append(dict(axis_mm=[px, py], face_gap_mm=gap, slot_indices=hits,
                             best_radial_margin_mm=max(margins)))
        supported = len(intervals) == len(rows) and all(abs(gap) <= 1e-7 for gap in gaps)
        travel = None
        if supported:
            travel = [max(lo for lo, _ in intervals), min(hi for _, hi in intervals)]
        result = dict(axes=rows, supported=supported, slot_direction=[dx, dy], shank_travel_bounds_mm=travel)
        if supported:
            result["installation"] = _installation(rows, seats, slots, base.bbox.zmin, support, taps,
                                                   (dx, dy), witness.hardware)
        return result
    return check


def _points(group, kinds, minimum, maximum):
    pts = [i.xyz[:2] for i in group.instances]
    if (group.face != "top" or group.type not in kinds or group.slot or group.plate_box
            or not minimum <= len(pts) <= maximum or len(set(pts)) != len(pts)):
        raise ValueError(f"{group.name}: expected {minimum}..{maximum} distinct top-face {kinds} centers")
    return pts


def _window(base, moving, limits):
    result = {}
    for name, group in (("base", base), ("moving", moving)):
        if group.diameter_tolerance is None:
            continue
        diam = Decimal(str(group.drill))
        lo, hi = (diam + Decimal(str(x)) for x in group.diameter_tolerance)
        result[name + "_bore_mm"] = [float(lo), float(hi)]
        if limits:
            result[name + "_diametral_clearance_mm"] = [
                float(lo - Decimal(str(limits.pin_max_mm))), float(hi - Decimal(str(limits.pin_min_mm)))]
    if "base_bore_mm" in result and "moving_bore_mm" in result:
        # Necessary bounds only, before pitch error, retention load or material effects.
        floor = result["base_bore_mm"][1]
        ceiling = result["moving_bore_mm"][0]
        result["uniform_pin_press_base_slip_moving"] = dict(
            diameter_strictly_above_mm=floor, diameter_strictly_below_mm=ceiling,
            open_interval_exists=floor < ceiling)
    if limits and "moving_diametral_clearance_mm" in result:
        # A free translation splits pitch mismatch equally between the two circular bores.
        error = Decimal(str(limits.installed_pin_pitch_error_mm)) + Decimal(str(limits.moving_bore_pitch_error_mm))
        residual = Decimal(str(result["moving_diametral_clearance_mm"][0])) - error
        result.update(worst_pitch_difference_mm=float(error), radial_margin_mm=float(residual / 2),
                      pitch_screen="interference_possible" if residual < 0 else
                      "zero_margin" if residual == 0 else "positive_margin")
    else:
        result["pitch_screen"] = "missing_limits"
    return result


def screen_locator_pair(base: PartSpec, moving: PartSpec, base_bores: str, moving_bores: str,
                        base_taps: str, moving_mounts: str, limits: LocatorLimits | None = None,
                        slot_witness: SlotWitness | None = None):
    base, moving = resolve_part(base), resolve_part(moving)
    check = _slot_witness(base, moving, slot_witness) if slot_witness else None

    def groups(spec, a, b):
        holes = {h.name: h for h in spec.holes}
        if a not in holes or b not in holes or a == b:
            raise ValueError(f"{spec.name}: specify two distinct hole groups")
        return holes[a], holes[b]

    fixed, taps = groups(base, base_bores, base_taps)
    loose, mounts = groups(moving, moving_bores, moving_mounts)
    targets = _points(fixed, ("simple",), 2, 64)
    (x, y), (u, v) = _points(loose, ("simple",), 2, 2)
    threads = _points(taps, ("tapped",), 2, 256)
    bolts = _points(mounts, ("counterbore", "clearance"), 2, 32)
    if (not loose.through or not mounts.through or taps.nominal != mounts.nominal or fixed.drill != loose.drill
            or mounts.drill <= taps.nominal):
        raise ValueError("require through moving holes and matching nominal pin and screw sizes")
    pitch = math.hypot(u-x, v-y)
    if pitch < 1e-5:
        raise ValueError("locator spacing is too small")
    paths = bore_path_checker(base, moving, fixed, loose)
    matches = []
    for i, j in permutations(range(len(targets)), 2):
        a, b = targets[i]
        c, d = targets[j]
        span = math.hypot(c-a, d-b)
        if abs(span-pitch) > 1e-7:
            continue
        cosine = ((c-a)*(u-x)+(d-b)*(v-y))/(span*pitch)
        sine = ((d-b)*(u-x)-(c-a)*(v-y))/(span*pitch)
        tx, ty = a-cosine*x+sine*y, b-sine*x-cosine*y
        indices = []
        for px, py in bolts:
            location = tx+cosine*px-sine*py, ty+sine*px+cosine*py
            hits = [k for k, point in enumerate(threads) if math.dist(location, point) <= 1e-7]
            if len(hits) != 1 or hits[0] in indices:
                break
            indices.append(hits[0])
        else:
            matches.append(dict(base_bore_indices=[i, j], base_tap_indices=indices,
                                rotation_deg=math.degrees(math.atan2(sine, cosine)), translation_mm=[tx, ty]))
            if paths:
                matches[-1]["bore_paths"] = paths((i, j), cosine, sine, tx, ty)
            if check:
                matches[-1]["slot_check"] = check(cosine, sine, tx, ty)
    stations = {tuple(sorted(m["base_bore_indices"])) for m in matches}
    return dict(pitch_mm=pitch, candidates=matches, station_count=len(stations),
                limits=_window(fixed, loose, limits) if matches else None,
                native_binding_verified=False, production_release=False)

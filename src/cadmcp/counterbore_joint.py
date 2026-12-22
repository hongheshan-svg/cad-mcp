"""Screen one family of directly seated screws and place stepped inspection envelopes."""
from decimal import Decimal
import math
from typing import Literal

from pydantic import Field, model_validator

from .ir.assembly import MountingSite
from .ir.common import Strict
from .screw_geometry import ScrewGeometry, measure_screw
from .selection_order import screening_only
from .slot_layout import Allowance, Length


class ScrewOption(Strict):
    code: str = Field(min_length=1, max_length=100)
    length_mm: Length = Field(description="头下至杆端")
    length_error_mm: Allowance = Field(description="头下长双向误差上界")
    full_start_mm: Allowance = Field(description="头下至外螺纹首个完整牙的最大距离，含光杆与退刀")
    tip_loss_mm: Allowance = Field(description="杆端不完整牙长度上界")
    root_mm: Length | None = Field(None, description="头下圆角在支承面处的外径，按直通孔口筛选。未知留空")
    unit_cost: Allowance | None = None

    @model_validator(mode="after")
    def meaningful(self):
        if not self.code.strip() or self.length_mm <= self.length_error_mm:
            raise ValueError("a code and a positive minimum length are required")
        return self


class ScrewScreen(Strict):
    basis: str = Field(min_length=1, max_length=1024, description="同一螺纹、头型、构型、方向、极限尺寸与要求的依据")
    prefix: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9]{0,22}$", description="试装包络专用唯一前缀")
    gauge_material: str = Field(min_length=1, max_length=80, description="仅用于包络建模，不指定采购件材料")
    gauge_density_kg_m3: Length
    thread_depth_error_mm: Allowance
    pilot_depth_error_mm: Allowance
    grip_error_mm: Allowance = Field(description="夹持厚度双向误差，含板厚与沉孔深度影响")
    tap_entry_loss_mm: Allowance
    tap_end_loss_mm: Allowance
    major_mm: Length
    pitch_mm: Length
    head_diameter_mm: Length
    head_height_mm: Length
    radial_allowance_mm: Allowance = Field(description="杆与头相对各孔壁的最坏单边损失，含位置和尺寸误差")
    recess_allowance_mm: Allowance = Field(description="头高和沉孔深度误差合计的轴向损失")
    min_tip_reserve_mm: Allowance = Field(description="相对通孔出口或盲孔攻牙深度的最小退让")
    min_web_mm: Allowance = Field(0, description="扣除夹持误差后的余壁下限，0 仅要求正厚度")
    min_head_cover_mm: Allowance = Field(0, description="扣除沉入损失后的头顶退让下限")
    min_overlap_mm: Length = Field(description="完整内外螺纹轴向几何交集下限，须另核承载")
    options: list[ScrewOption] = Field(min_length=1, max_length=48)


class CounterboreJoint(ScrewScreen):
    mouth_drop_mm: Allowance = Field(0, description="同组最不利孔口降面量，按原基面计。降面误差另计入 recess_allowance_mm")
    sites: list[MountingSite] = Field(min_length=1, max_length=256)
    tap_type: Literal["through", "blind"]
    thread_depth_mm: Length = Field(description="盲孔螺纹深，通孔为全厚攻丝的板厚")

    @model_validator(mode="after")
    def compatible(self):
        if (not self.basis.strip() or not self.gauge_material.strip()
                or len({o.code.strip().casefold() for o in self.options}) != len(self.options)):
            raise ValueError("joint basis and unique option codes required")
        first = self.sites[0]
        if (first.hole_type != "counterbore" or first.drill_profile or first.clearance_groove
                or not first.drill_diameter_mm < self.major_mm < self.head_diameter_mm
                or not 0 < self.pitch_mm < self.major_mm
                or not math.isfinite(self.thread_depth_mm / self.pitch_mm)):
            raise ValueError("expected a cylindrical pilot, direct counterbore and matching nominal thread")
        if any(o.root_mm is not None and not self.major_mm <= o.root_mm < self.head_diameter_mm
               for o in self.options):
            raise ValueError("root diameter must lie between the shank and the head")
        if self.mouth_drop_mm >= first.seat_depth_mm:
            raise ValueError("mouth drop reaches counterbore seat")
        excluded = {"tap", "plate", "inward", "entry_mm"}
        shape = first.model_dump(exclude=excluded)
        for i, site in enumerate(self.sites):
            if not all(math.isfinite(v) and abs(v) <= 1e6 for v in (*site.entry_mm, site.web_mm, site.drill_depth_mm,
                                                                     site.seat_depth_mm, site.seat_diameter_mm,
                                                                     site.clearance_diameter_mm) if v is not None):
                raise ValueError("mounting site outside supported range")
            if site.model_dump(exclude=excluded) != shape:
                raise ValueError("split different hole stacks into separate requests")
            if any(math.dist(site.entry_mm, q.entry_mm) < 1e-6 for q in self.sites[:i]):
                raise ValueError("duplicate mounting position")
        if (self.thread_depth_mm <= self.thread_depth_error_mm or first.web_mm <= self.grip_error_mm
                or first.drill_depth_mm <= self.pilot_depth_error_mm):
            raise ValueError("nonpositive lower dimension")
        if self.tap_type == "through" and (first.drill_depth_mm != self.thread_depth_mm
                                           or self.thread_depth_error_mm != self.pilot_depth_error_mm):
            raise ValueError("full through thread and pilot share the same plate thickness limits")
        return self


def _d(n):
    return Decimal(str(n))


def minimum_thread_overlap(req, option, grip, tap):
    """Minimum axial intersection, with Decimal nominal grip and minimum tap depth."""
    length = _d(option.length_mm)
    # Relative to the tapped face, the complete male thread spans
    # [start - grip, projection - tip_loss]. Check both grip limits:
    # increasing grip moves BOTH ends, so combining independent endpoints is wrong.
    def overlap(actual_grip):
        start = max(_d(req.tap_entry_loss_mm), _d(option.full_start_mm) - actual_grip)
        stop = min(tap - _d(req.tap_end_loss_mm),
                   length - _d(option.length_error_mm) - actual_grip - _d(option.tip_loss_mm))
        return max(Decimal(0), stop-start)

    shortest = grip - _d(req.grip_error_mm)
    return min(overlap(shortest), overlap(grip + _d(req.grip_error_mm)))


def _head_stack(req):
    return _d(req.mouth_drop_mm) + _d(req.head_height_mm) + _d(req.recess_allowance_mm)


def _screen(req, option):
    site = req.sites[0]
    length, grip = _d(option.length_mm), _d(site.web_mm)
    error = _d(option.length_error_mm) + _d(req.grip_error_mm)
    low, high = length-grip-error, length-grip+error
    tap = _d(req.thread_depth_mm) - _d(req.thread_depth_error_mm)
    pilot = _d(site.drill_depth_mm) - _d(req.pilot_depth_error_mm)
    shortest = grip - _d(req.grip_error_mm)
    shared = minimum_thread_overlap(req, option, grip, tap)
    radial = _d(req.radial_allowance_mm)
    metrics = dict(projection_min_mm=low, projection_max_mm=high, overlap_min_mm=shared,
                   pitch_spans_min=shared / _d(req.pitch_mm), thread_reserve_mm=tap-high,
                   pilot_reserve_mm=pilot-high, runout_reserve_mm=shortest-_d(option.full_start_mm),
                   head_radial_mm=(_d(site.seat_diameter_mm)-_d(req.head_diameter_mm))/2-radial,
                   rod_radial_mm=(_d(site.clearance_diameter_mm)-_d(req.major_mm))/2-radial,
                   local_depth_mm=_d(site.seat_depth_mm)-_d(req.mouth_drop_mm),
                   head_cover_mm=_d(site.seat_depth_mm)-_head_stack(req),
                   head_overhang_mm=(_d(req.head_diameter_mm)-_d(site.clearance_diameter_mm))/2-radial)
    failures = [k for k in ("head_radial_mm", "rod_radial_mm", "head_overhang_mm") if metrics[k] <= 0]
    if option.root_mm is not None:
        metrics["fillet_radial_mm"] = (_d(site.clearance_diameter_mm)-_d(option.root_mm))/2-radial
        if metrics["fillet_radial_mm"] <= 0:
            failures.append("fillet_radial_mm")
    metrics["web_min_mm"] = shortest
    if shortest < _d(req.min_web_mm):
        failures.append("thin_web")
    if metrics["head_cover_mm"] < _d(req.min_head_cover_mm):
        failures.append("head_cover_mm")
    if metrics["runout_reserve_mm"] < 0:
        failures.append("runout_reserve_mm")
    if req.tap_type == "blind":
        if _d(req.thread_depth_mm) + _d(req.thread_depth_error_mm) > pilot:
            failures.append("thread_beyond_pilot")
        if pilot <= high:
            failures.append("pilot_bottom")
    if tap-high < _d(req.min_tip_reserve_mm):
        failures.append("exit_reserve" if req.tap_type == "through" else "thread_reserve")
    if shared < _d(req.min_overlap_mm):
        failures.append("insufficient_overlap")
    # Invert the same inequalities with only nominal length free. A new
    # catalogue size may have a different runout or tolerance, so re-screen it.
    window = None
    if set(failures) <= {"pilot_bottom", "exit_reserve", "thread_reserve", "insufficient_overlap"}:
        longest = grip + _d(req.grip_error_mm)
        needed = _d(req.min_overlap_mm)
        start_loss = _d(option.full_start_mm)
        entry_loss = _d(req.tap_entry_loss_mm)
        max_start = max(entry_loss, start_loss - shortest)
        lower = max(longest + entry_loss, start_loss) + needed + _d(option.tip_loss_mm) + _d(option.length_error_mm)
        stop = tap - _d(req.min_tip_reserve_mm)
        open_end = req.tap_type == "blind" and pilot <= stop
        upper = (pilot if open_end else stop) + grip - error
        if (tap - _d(req.tap_end_loss_mm) >= max_start + needed
                and (lower < upper or (lower == upper and not open_end))):
            window = dict(min_mm=float(lower), max_mm=float(upper), max_inclusive=not open_end)
    # With a fixed local stack T, changing the seat depth d changes the web
    # to T-d. The runout check keeps the full-thread start behind the entry.
    # This inverse check says nothing about the remaining wall's strength.
    seat_window = None
    variable = {"pilot_bottom", "exit_reserve", "thread_reserve", "insufficient_overlap",
                "runout_reserve_mm", "head_cover_mm", "thin_web"}
    needed = _d(req.min_overlap_mm) + _d(req.tap_entry_loss_mm)
    if set(failures) <= variable and tap - _d(req.tap_end_loss_mm) >= needed:
        stack = grip + _d(site.seat_depth_mm)
        lower = max(_head_stack(req) + _d(req.min_head_cover_mm),
                    stack + error + needed + _d(option.tip_loss_mm) - length)
        wall_limit = stack - _d(req.grip_error_mm)
        pilot_limit = stack + pilot - length - error
        upper = min(wall_limit - max(_d(option.full_start_mm), _d(req.min_web_mm)),
                    stack + tap - _d(req.min_tip_reserve_mm) - length - error)
        if req.tap_type == "blind":
            upper = min(upper, pilot_limit)
        inclusive = upper < wall_limit and (req.tap_type != "blind" or upper < pilot_limit)
        if lower < upper or (lower == upper and inclusive):
            seat_window = dict(min_mm=float(lower), max_mm=float(upper), max_inclusive=inclusive,
                               stack_mm=float(stack))
    return dict(code=option.code, length_mm=option.length_mm, failures=failures, length_window=window,
                seat_depth_window=seat_window, radial_budget=_radial_budget(req, option),
                axial_budget=None if failures else _axial_budget(req, option),
                total_cost=None if option.unit_cost is None else float(_d(option.unit_cost)*len(req.sites)),
                **{k: float(v) for k, v in metrics.items()})


def _radial_budget(req, option):
    """Invert the direct cylindrical seat constraints one input at a time."""
    if option.root_mm is None:
        return None
    site = req.sites[0]
    seat, bore, major, head, root, loss = map(_d, (
        site.seat_diameter_mm, site.clearance_diameter_mm, req.major_mm,
        req.head_diameter_mm, option.root_mm, req.radial_allowance_mm))
    # root >= major, so its clearance also bounds shank clearance.
    limits = dict(head_wall=(seat-head)/2, bearing_width=(head-bore)/2, root=(bore-root)/2)
    limit = min(limits.values())
    allowance = None
    if limit > 0:
        allowance = dict(max_exclusive_mm=float(limit),
                         max_whole_um=math.ceil(limit*1000)-1,
                         controlling=[k for k, value in limits.items() if value == limit])
    root_max = bore-2*loss
    root_window = None
    if major < root_max and min(limits["head_wall"], limits["bearing_width"]) > loss:
        root_window = dict(min_inclusive_mm=float(major), max_exclusive_mm=float(root_max))
    bore_min, bore_max = root+2*loss, head-2*loss
    bore_window = None
    if bore_min < bore_max and limits["head_wall"] > loss:
        bore_window = dict(min_exclusive_mm=float(bore_min), max_exclusive_mm=float(bore_max))
    return dict(radial_allowance=allowance, root_diameter=root_window, clearance_diameter=bore_window,
                basis="straight_bore_single_variable", production_release=False)


def _axial_budget(req, option, follow_margin=None):
    """Extra whole micrometres per error bound, with other design inputs fixed.

    For a passing stack the runout condition keeps the first full male
    thread at or behind the tapped face. Overlap therefore reduces to
    two separate bounds on the male and female complete thread ends.
    """
    site = req.sites[0]
    grip = _d(site.web_mm)
    web = grip - _d(req.grip_error_mm)
    reach = _d(option.length_mm) - _d(option.length_error_mm) - grip - _d(req.grip_error_mm)
    high = _d(option.length_mm) + _d(option.length_error_mm) - web
    tap = _d(req.thread_depth_mm) - _d(req.thread_depth_error_mm)
    needed = _d(req.tap_entry_loss_mm) + _d(req.min_overlap_mm)
    blind = req.tap_type == "blind"
    # Each affected independent error consumes one unit of slack.
    constraints = [
        ("positive_web", web, "g", True),
        ("thin_web", web - _d(req.min_web_mm), "g", False),
        ("runout_reserve_mm", web - _d(option.full_start_mm), "g", False),
        ("male_overlap", reach - _d(option.tip_loss_mm) - needed, "gl", False),
        ("female_overlap", tap - _d(req.tap_end_loss_mm) - needed, "t", False),
        ("thread_reserve" if blind else "exit_reserve",
         tap - high - _d(req.min_tip_reserve_mm), "glt", False),
    ]
    fields = dict(grip_error_mm="g", length_error_mm="l", thread_depth_error_mm="t")
    if blind:
        pilot = _d(site.drill_depth_mm) - _d(req.pilot_depth_error_mm)
        fields["pilot_depth_error_mm"] = "p"
        constraints.extend([
            ("thread_beyond_pilot", pilot - _d(req.thread_depth_mm) - _d(req.thread_depth_error_mm), "tp", False),
            ("pilot_bottom", pilot - high, "glp", True),
        ])
    if follow_margin is not None:
        constraints.append(("screw_not_clear", follow_margin, "l", True))

    def budget(active):
        limits = {}
        for name, slack, affected, strict in constraints:
            count = sum(key in active for key in affected)
            if count:
                # Compute the integer limit before dividing, including open endpoints.
                numerator, denominator = slack.as_integer_ratio()
                limits[name] = (1000 * numerator - int(strict)) // (count * denominator)
        cap = min(limits.values())
        return dict(extra_um=cap, limiting=[key for key, value in limits.items() if value == cap])

    return dict(independent={key: budget(code) for key, code in fields.items()},
                simultaneous=budget("".join(fields.values())), through_depth_coupled=not blind,
                includes_follow=follow_margin is not None, production_release=False)


def gauge_solid(screws, screen, grip, radius):
    """Build the independent stepped reference for a directly seated trial gauge."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    length = screen["options"][screen["selected"]]["length_mm"]
    expected = None
    z = 0
    for r, span in ((screws.head_diameter_mm/2, screws.head_height_mm),
                    (screws.major_mm/2, grip), (radius, length-grip)):
        axis = gp_Ax2(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1))
        piece = BRepPrimAPI_MakeCylinder(axis, r, span).Solid()
        expected = piece if expected is None else BRepAlgoAPI_Fuse(expected, piece).Shape()
        z += span
    return expected


def _trial(req, option):
    site = req.sites[0]
    name = req.prefix + "Gauge"
    # The threaded portion is a pilot-sized gauge, not a model of mating threads.
    part = dict(kind="part", name=name, part_no="TEST-" + req.prefix, title="沉孔螺钉试装包络",
                material=req.gauge_material, material_density_kg_m3=req.gauge_density_kg_m3,
                surface_treatment="几何试算，禁止采购",
                parameters=dict(Head=req.head_height_mm, Cap=req.head_diameter_mm, Rod=req.major_mm,
                                Grip=site.web_mm, Pilot=site.drill_diameter_mm, Length=option.length_mm),
                base=dict(type="shaft", steps=[
                    dict(length="Head", diameter="Cap"), dict(length="Grip", diameter="Rod"),
                    dict(length="Length-Grip", diameter="Pilot")]))
    components = []
    for i, q in enumerate(req.sites, 1):
        x, y, z = q.inward
        tilt = math.degrees(math.atan2(math.hypot(x, y), z))
        spin = math.degrees(math.atan2(y, x)) if x or y else 0.
        offset = [p - n * (q.web_mm + req.head_height_mm) for p, n in zip(q.entry_mm, q.inward)]
        components.append(dict(id=f"{req.prefix}_{i}", source="part:" + name,
                               place=dict(mode="offset_csys", offset=offset, rotate=[0., tilt, spin])))
    return dict(part=part, components=components, inspection_only=True, threaded_zone="pilot_diameter",
                material_placeholder=True)


class SeatAdjustment(Strict):
    basis: str = Field(min_length=1, max_length=1024, pattern=r"\S")
    min_depth_mm: Length
    max_depth_mm: Length
    step_mm: Length = Field(description="以 min_depth_mm 为起点的沉孔深度步距")
    min_web_mm: Length = Field(description="扣除夹持厚度误差后要求的最小剩余壁厚")
    extra_overlap_mm: Allowance
    extra_tip_reserve_mm: Allowance
    min_head_cover_mm: Allowance
    deepen_only: bool = Field(strict=True, description="已加工件仅允许加深，不能补回材料")

    @model_validator(mode="after")
    def bounds(self):
        if not 0 <= _d(self.max_depth_mm)-_d(self.min_depth_mm) < 512*_d(self.step_mm):
            raise ValueError("expected an ordered depth range with at most 512 steps")
        return self


def _adjust_seat(req, adjustment):
    site = req.sites[0]
    current = _d(site.seat_depth_mm)
    stack = current + _d(site.web_mm)
    # Keep the stricter floor and preserve additional margins on downstream replay.
    overlap = _d(req.min_overlap_mm) + _d(adjustment.extra_overlap_mm)
    reserve = _d(req.min_tip_reserve_mm) + _d(adjustment.extra_tip_reserve_mm)
    if any(_d(float(v)) != v for v in (overlap, reserve)):
        raise ValueError("combined margins outside supported numeric resolution")
    req = CounterboreJoint.model_validate(dict(
        req.model_dump(), min_web_mm=max(req.min_web_mm, adjustment.min_web_mm),
        min_head_cover_mm=max(req.min_head_cover_mm, adjustment.min_head_cover_mm),
        min_overlap_mm=float(overlap), min_tip_reserve_mm=float(reserve)))
    best = [None] * len(req.options)
    counts = dict(shallower=0, thin_web=0, insufficient_cover=0, screened=0)
    for i in range(512):
        depth = _d(adjustment.min_depth_mm) + i*_d(adjustment.step_mm)
        if depth > _d(adjustment.max_depth_mm):
            break
        web = stack - depth
        if adjustment.deepen_only and depth < current:
            counts["shallower"] += 1
            continue
        if web - _d(req.grip_error_mm) < _d(req.min_web_mm):
            counts["thin_web"] += 1
            continue
        if depth - _head_stack(req) < _d(req.min_head_cover_mm):
            counts["insufficient_cover"] += 1
            continue
        if _d(float(depth)) != depth or _d(float(web)) != web or web > 1_000_000:
            raise ValueError("seat or web outside supported numeric resolution")
        # Each mounting site has the same stack. Only the selected proposal
        # needs a full assembly trial, but screen each candidate independently.
        revised = site.model_copy(update=dict(seat_depth_mm=float(depth), web_mm=float(web)))
        local = req.model_copy(update=dict(sites=[revised] * len(req.sites)))
        counts["screened"] += 1
        for j, option in enumerate(req.options):
            if option.root_mm is None:
                continue
            row = _screen(local, option)
            if row["failures"]:
                continue
            key = (abs(depth-current), depth)
            if best[j] is None or key < best[j][0]:
                best[j] = (key, dict(option_index=j, seat_depth_mm=float(depth), web_mm=float(web),
                                     web_min_mm=float(web-_d(req.grip_error_mm)),
                                     change_mm=float(depth-current), screen=row))
    candidates = [item[1] for item in best if item]
    priced = bool(candidates) and all(c["screen"]["total_cost"] is not None for c in candidates)

    def rank(c):
        return (c["screen"]["total_cost"] if priced else 0, abs(c["change_mm"]),
                c["seat_depth_mm"], c["option_index"])

    candidates.sort(key=rank)
    revised_request = trial = None
    if candidates:
        choice = candidates[0]
        data = req.model_dump()
        for q in data["sites"]:
            q.update(seat_depth_mm=choice["seat_depth_mm"], web_mm=choice["web_mm"])
        # Keep the chosen hardware on replay, even if another option at
        # this depth would win without the additional trial margins.
        data["options"] = [data["options"][choice["option_index"]]]
        final = CounterboreJoint.model_validate(data)
        option = final.options[0]
        if _screen(final, option) != choice["screen"]:
            raise ValueError("revised stack does not reproduce the proposed screen")
        revised_request = final.model_dump(mode="json")
        trial = _trial(final, option)
    return dict(inputs=adjustment.model_dump(mode="json"), stack_mm=float(stack), depth_counts=counts,
                candidates=candidates, selected=0 if candidates else None,
                missing_root_codes=[o.code for o in req.options if o.root_mm is None],
                hardware_cost_compared=priced and len(candidates) > 1,
                revised_request=revised_request, trial=trial, production_release=False,
                pending=["web_strength", "machining_cost", "neighbor_clearance", "tool_access", "drawing_revision"])


class TapPlacement(Strict):
    """Mating part origin and fixed XYZ rotations in the mounting schedule frame."""
    group: str = Field(min_length=1)
    offset_mm: tuple[float, float, float]
    rotate_deg: tuple[float, float, float]

    @model_validator(mode="after")
    def finite(self):
        if not all(math.isfinite(v) for v in (*self.offset_mm, *self.rotate_deg)):
            raise ValueError("finite mounting transform required")
        return self


def _tap_review(request, tap_part, placement):
    from .ir.assembly_resolve import apply, matmul, rotate_xyz, translate
    from .ir.resolve import resolve_part
    from .nominal_mounting import local_bore_span

    part = resolve_part(tap_part)
    holes = [h for h in part.holes if h.name == placement.group and h.type == "tapped"]
    if len(holes) != 1 or len({s.tap for s in request.sites}) != 1:
        raise ValueError("expected one tapped group on one mating instance")
    h = holes[0]
    if (len(h.instances) != len(request.sites) or h.through != (request.tap_type == "through")
            or abs(h.nominal - request.major_mm) > 1e-7 or h.cbore or h.csink or h.intermediate_recesses):
        raise ValueError("tap type, count or nominal diameter differs from mating group")
    rotation = rotate_xyz(*placement.rotate_deg)
    matrix = matmul(translate(*placement.offset_mm), rotation)
    rows = []
    seen = set()
    for inst in h.instances:
        mouth = apply(matrix, inst.xyz)
        inward = apply(rotation, tuple(-n for n in inst.normal))
        matches = [i for i, site in enumerate(request.sites) if math.dist(site.entry_mm, mouth) < 1e-6
                   and math.dist(site.inward, inward) < 1e-8]
        if len(matches) != 1 or matches[0] in seen:
            raise ValueError("mating tap position or direction differs from mounting schedule")
        i = matches[0]
        seen.add(i)
        site = request.sites[i]
        if h.through:
            depth = local_bore_span(part, inst, h.nominal / 2)
            if depth is None:
                raise ValueError("through tap requires a uniform local material span")
            thread = depth
        else:
            depth, thread = h.depth, h.thread_depth
        if (thread is None or abs(site.drill_diameter_mm - h.drill) > 1e-7
                or abs(site.drill_depth_mm - depth) > 1e-7 or abs(request.thread_depth_mm - thread) > 1e-7):
            raise ValueError(f"site {i} differs from tap pilot diameter {h.drill:g}, depth {depth:g}, "
                             f"thread depth {thread} mm")
        rows.append(dict(site=i, instance=inst.index, entry_mm=mouth, inward=inward,
                         pilot_mm=h.drill, depth_mm=depth, thread_depth_mm=thread))
    return dict(part_no=part.part_no, placement=placement.model_dump(mode="json"), sites=rows,
                basis="local_stock_before_finishes" if h.through else "declared_blind_depths",
                pending=["edge_finishes", "intersecting_holes", "thread_pitch_and_class", "native_readback"])


def _channel_request(request, plate, group):
    """Bind a full group in plate coordinates. Keep the uncut datum for grip."""
    from .ir.counterbore_channels import counterbore_channels
    from .ir.resolve import resolve_part

    part = resolve_part(plate)
    holes = [h for h in part.holes if h.name == group]
    if len(holes) != 1 or not holes[0].cbore or not holes[0].through or holes[0].intermediate_recesses:
        raise ValueError("expected one through counterbore group")
    hole = holes[0]
    site = request.sites[0]
    if (len(hole.instances) != len(request.sites) or len({q.plate for q in request.sites}) != 1
            or any(abs(a-b) > 1e-7 for a, b in zip((*hole.cbore, hole.drill),
                   (site.seat_diameter_mm, site.seat_depth_mm, site.clearance_diameter_mm)))):
        raise ValueError("counterbore group and mounting schedule differ")
    cuts = [c for c in counterbore_channels(part) if c["group"] == group]
    if any(c["reaches_seat"] for c in cuts):
        raise ValueError("channel reaches seat, review support before screw selection")
    seen = set()
    rows = []
    for i, q in enumerate(request.sites):
        mouth = [p - n * (q.web_mm + q.seat_depth_mm) for p, n in zip(q.entry_mm, q.inward)]
        matches = [inst.index for inst in hole.instances if math.dist(mouth, inst.xyz) < 1e-6
                   and math.dist(q.inward, [-n for n in inst.normal]) < 1e-8]
        if len(matches) != 1 or matches[0] in seen:
            raise ValueError("mounting position or direction differs from plate-local counterbore")
        index = matches[0]
        seen.add(index)
        local = [c for c in cuts if c["instance"] == index]
        if len(local) > 1:
            raise ValueError("multiple channels at one mouth require solid review")
        drop = local[0]["mouth_drop_mm"] if local else 0.
        rows.append(dict(site=i, instance=index, mouth_drop_mm=drop, channels=local))
    if not cuts:
        raise ValueError("no supported transverse mouth channel found in group")
    loss = max(request.mouth_drop_mm, max(row["mouth_drop_mm"] for row in rows))
    bound = CounterboreJoint.model_validate(dict(request.model_dump(), mouth_drop_mm=loss))
    return bound, dict(group=group, sites=rows, effective_request=bound.model_dump(mode="json"))


class BoreOption(Strict):
    diameter_mm: Length
    total_cost: Allowance | None = None


class BoreAdjustment(Strict):
    basis: str = Field(min_length=1, max_length=1024)
    options: list[BoreOption] = Field(min_length=1, max_length=48)
    min_root_gap_mm: Length
    min_bearing_width_mm: Length

    @model_validator(mode="after")
    def distinct(self):
        if not self.basis.strip() or len({o.diameter_mm for o in self.options}) != len(self.options):
            raise ValueError("provide a basis and distinct trial diameters")
        return self


def _adjust_bore(request, plate, group, adjustment):
    """Change only an explicit straight clearance bore. Keep all original failures."""
    from .ir.part import PartSpec
    from .ir.resolve import resolve_part
    from .rules import check_part

    spec = plate.model_dump(mode="json")
    holes = [h for h in spec["features"] if h["feature"] == "hole" and h["name"] == group]
    if len(holes) != 1 or not holes[0]["counterbore"] or holes[0].get("chamfer"):
        raise ValueError("bore trials require one explicit sharp counterbore")
    if any(holes[0].get(k) for k in ("tolerance", "diameter_tolerance", "position_overrides")):
        raise ValueError("review bore tolerances and individual overrides before changing diameter")
    option, = request.options
    site = request.sites[0]
    rows, trials = [], {}
    for item in adjustment.options:
        d = item.diameter_mm
        row = dict(diameter_mm=d, total_cost=item.total_cost, failures=[])
        rows.append(row)
        if not site.clearance_diameter_mm < d < site.seat_diameter_mm:
            row["failures"].append("not_enlargement_inside_seat")
            continue
        holes[0]["size"] = d
        revised = PartSpec.model_validate(spec)
        data = request.model_dump()
        for q in data["sites"]:
            q["clearance_diameter_mm"] = d
        bound, _ = _channel_request(CounterboreJoint.model_validate(data), revised, group)
        check = _screen(bound, option)
        findings = check_part(resolve_part(revised))
        row.update(screen=check, failures=list(check["failures"]))
        if any(f["severity"] == "error" for f in findings):
            row["failures"].append("part_rules")
        offset = _d(bound.radial_allowance_mm)
        gap = (_d(d) - _d(option.root_mm)) / 2 - offset
        width = (_d(bound.head_diameter_mm) - _d(d)) / 2 - offset
        row.update(root_gap_mm=float(gap), bearing_width_mm=float(width))
        if gap < _d(adjustment.min_root_gap_mm):
            row["failures"].append("root_gap")
        if width < _d(adjustment.min_bearing_width_mm):
            row["failures"].append("bearing_width")
        if not row["failures"]:
            trials[d] = (revised, bound, findings)
    valid = [r for r in rows if not r["failures"]]
    priced = bool(valid) and all(r["total_cost"] is not None for r in valid)
    result = dict(basis=adjustment.basis, options=rows, status="conflict", production_release=False,
                  min_root_gap_mm=adjustment.min_root_gap_mm,
                  min_bearing_width_mm=adjustment.min_bearing_width_mm,
                  cost_compared=priced and len(valid) > 1, trial=None)
    if valid:
        best = min(valid, key=lambda r: (r["total_cost"] if priced else 0, r["diameter_mm"]))
        revised, bound, findings = trials[best["diameter_mm"]]
        result.update(status="review", trial=dict(diameter_mm=best["diameter_mm"], group=group,
                      plate=revised.model_dump(mode="json"), request=bound.model_dump(mode="json"),
                      findings=findings, inspection_only=True))
    return result


def _fillet_probe(request, measurement, offset):
    """Parallel axes, sharp straight bore and a tangent quarter-circle under the head."""
    if type(offset) not in (int, float) or not 0 <= offset <= 1e6:
        raise ValueError("invalid radial offset")
    site = request.sites[0]
    root = _d(measurement["root_mm"])/2
    rod = _d(measurement["shank_mm"])/2
    bore = _d(site.clearance_diameter_mm)/2
    head = _d(measurement["head_diameter_mm"])/2
    shift = _d(offset)
    radius = root-rod
    intrusion = root+shift-bore
    result = dict(offset_mm=offset, root_gap_mm=float(-intrusion), rod_gap_mm=float(bore-rod-shift),
                  head_gap_mm=float(_d(site.seat_diameter_mm)/2-head-shift), production_release=False)
    if (root >= bore or radius > _d(site.web_mm) or bore+shift >= head
            or head+shift >= _d(site.seat_diameter_mm)/2 or rod+shift >= bore):
        return dict(result, status="outside_isolated_fillet_model")
    if intrusion <= 0:
        return dict(result, status="tangent" if intrusion == 0 else "clear",
                    axial_extent_mm=0., estimated_overlap_mm3=0.)

    # The offset rod is still clear. Integrate the circular segment outside
    # the bore along the fillet arc, where z=f(1-cos(t)), r=root-f sin(t).
    f, b, d = float(radius), float(bore), float(shift)
    angle = math.asin(float(intrusion/radius))

    def outside_area(t):
        r = float(root) - f*math.sin(t)
        x = (b*b-r*r-d*d)/(2*d)
        y = math.sqrt(max(0., (r-x)*(r+x)))
        area = r*r*math.atan2(y, x) - b*b*math.atan2(y, x+d) + d*y
        return max(0., area)

    def section(t):
        return outside_area(t)*f*math.sin(t)

    step = angle/256
    volume = math.fsum(section(i*step)*(4 if i%2 else 2) for i in range(1, 256))*step/3
    # Every slice lies inside the footprint at the shoulder. This independent
    # prism bound does not rely on convergence of the volume quadrature.
    depth = 2*f*math.sin(angle/2)**2
    bound = outside_area(0.)*depth
    if not 0 < volume <= bound:
        return dict(result, status="overlap", axial_extent_mm=depth, volume_unresolved=True)
    return dict(result, status="overlap", axial_extent_mm=depth, estimated_overlap_mm3=volume,
                ideal_volume_upper_mm3=bound)


@screening_only
def plan_counterbore_joint(request: CounterboreJoint, adjustment: SeatAdjustment | None = None, *,
                           plate=None, group=None, tap_part=None, tap_placement: TapPlacement | None = None,
                           screw_geometry: ScrewGeometry | None = None, fillet_offsets_mm=None,
                           bore_adjustment: BoreAdjustment | None = None) -> dict:
    if bore_adjustment is not None and (screw_geometry is None or plate is None or not group or adjustment is not None):
        raise ValueError("bore trials require a measured screw, plate and group without a seat adjustment")
    if fillet_offsets_mm is not None and (screw_geometry is None or not isinstance(fillet_offsets_mm, list)
                                          or not 1 <= len(fillet_offsets_mm) <= 64):
        raise ValueError("provide measured screw geometry and 1 to 64 fillet offsets")
    measurement = None
    if screw_geometry is not None:
        measurement = measure_screw(screw_geometry)
        if len(request.options) != 1:
            raise ValueError("one measured screw requires exactly one candidate")
        option = request.options[0]
        if (abs(measurement["length_mm"] - option.length_mm) > 1e-7
                or abs(measurement["shank_mm"] - request.major_mm) > 1e-7):
            raise ValueError("measured length or shank differs from screw candidate")
        if (option.tip_loss_mm + 1e-7 < measurement["tip_chamfer_mm"]
                or option.full_start_mm + 1e-7 < (measurement["root_mm"] - measurement["shank_mm"])/2):
            raise ValueError("thread loss assumptions exclude measured tip or root")
        data = request.model_dump()
        data["head_height_mm"] = measurement["head_height_mm"]
        data["head_diameter_mm"] = measurement["head_diameter_mm"]
        data["options"][0]["root_mm"] = measurement["root_mm"]
        request = CounterboreJoint.model_validate(data)
    if (tap_part is None) != (tap_placement is None):
        raise ValueError("tap_part and tap_placement must be provided together")
    tap_review = _tap_review(request, tap_part, tap_placement) if tap_part is not None else None
    binding = None
    if plate is not None or group is not None:
        if plate is None or not group:
            raise ValueError("plate and group must be provided together")
        request, binding = _channel_request(request, plate, group)
    rows = [_screen(request, o) for o in request.options]
    result = rank_screws(request, rows)
    if measurement:
        result["screw_review"] = dict(measured=measurement, effective_request=request.model_dump(mode="json"),
                                      pending=["source_identity", "thread_geometry", "tolerances", "allocation"])
        if fillet_offsets_mm is not None:
            result["screw_review"]["fillet_probes"] = [
                _fillet_probe(request, measurement, offset) for offset in fillet_offsets_mm]
    if tap_review:
        result["tap_review"] = tap_review
    if binding:
        result["channel_review"] = binding
    if bore_adjustment is not None:
        result["bore_adjustment"] = _adjust_bore(request, plate, group, bore_adjustment)
    if adjustment is not None:
        result["adjustment"] = _adjust_seat(request, adjustment)
    return result


def rank_screws(request, rows):
    """Rank the original option indices after all requested exclusion checks."""
    valid = [i for i, r in enumerate(rows) if not r["failures"]]
    priced = bool(valid) and all(rows[i]["total_cost"] is not None for i in valid)
    # Among equally priced or unpriced options, balance excess overlap and end reserve.
    def rank(i):
        row = rows[i]
        margin = min(row["overlap_min_mm"] - request.min_overlap_mm,
                     row["thread_reserve_mm"] - request.min_tip_reserve_mm)
        return (row["total_cost"] if priced else 0, -margin, row["length_mm"], i)

    winner = min(valid, key=rank, default=None)
    return dict(status="review" if valid else "conflict", basis=request.basis, quantity=len(request.sites),
                geometry_only=True, production_release=False, cost_compared=priced and len(valid) > 1,
                options=rows, selected=winner,
                trial=None if winner is None else _trial(request, request.options[winner]),
                pending=["thread_identity_and_tolerances", "bearing_face_and_strength", "torque_and_retention",
                         "installation_access", "assembly_interference"])


def _opposed_through_sites(groups):
    """Match opposite mouths of the same full-depth tap in assembly coordinates."""
    seen = []
    paired = set()
    for group in groups:
        if group.tap_type != "through":
            continue
        for i, site in enumerate(group.sites, 1):
            name = f"{group.prefix}_{i}"
            for other, previous, label in seen:
                if previous.tap != site.tap:
                    continue
                delta = tuple(b-a for a, b in zip(previous.entry_mm, site.entry_mm))
                span = math.hypot(*delta)
                direction = tuple(x / span for x in delta)
                if (math.dist(direction, previous.inward) > 1e-7
                        or math.dist(direction, tuple(-v for v in site.inward)) > 1e-7):
                    continue
                if span > max(site.drill_depth_mm, previous.drill_depth_mm) + 1e-6:
                    continue  # separate walls
                if (abs(span - site.drill_depth_mm) > 1e-6 or group.thread_depth_mm != other.thread_depth_mm
                        or group.thread_depth_error_mm != other.thread_depth_error_mm
                        or site.drill_diameter_mm != previous.drill_diameter_mm
                        or name in paired or label in paired):
                    raise ValueError("inconsistent opposing through-hole geometry or tolerance")
                paired.update((label, name))
                yield other, group, label, name, site.tap
            seen.append((group, site, name))


def _opposed_gap(a, b, left, right):
    # Thickness is shared. The two length and grip tolerances are independent.
    def reach(group, screw):
        return (_d(screw.length_mm) + _d(screw.length_error_mm)
                - _d(group.sites[0].web_mm) + _d(group.grip_error_mm))

    return _d(a.thread_depth_mm) - _d(a.thread_depth_error_mm) - reach(a, left) - reach(b, right)


def _grouped_screws(groups, catalog, feasible, checks, pairs, acceptable):
    """One code per group, shared across all of its opposed and unopposed sites."""
    result = dict(status="conflict", geometry_only=True, production_release=False,
                  groups=[], pairs=[], total_cost=None, optimized=False)
    if not all(feasible.values()):
        return result
    codes = set().union(*feasible.values())
    reach = {c: _d(catalog[c].length_mm) + _d(catalog[c].length_error_mm) for c in codes}
    shortest = {p: min(row, key=lambda c: (reach[c], c)) for p, row in feasible.items()}
    neighbors = {g.prefix: {} for g in groups}
    # Shortest maximum reach is a constructive feasibility bound for all edges at once.
    for a, b, *_ in pairs:
        x, y = a.prefix, b.prefix
        gap = _opposed_gap(a, b, catalog[shortest[x]], catalog[shortest[y]])
        if not acceptable(gap):
            return result
        neighbors[x][y] = neighbors[y][x] = gap

    # Exact integer price units, including fractional quotes. Missing quotes
    # disable price ranking for the entire comparison.
    priced = all(catalog[c].unit_cost is not None for c in codes)
    ratios = {c: _d(catalog[c].unit_cost if priced else 0).as_integer_ratio() for c in codes}
    scale = math.lcm(*(d for _, d in ratios.values()))
    units = {c: n * (scale // d) for c, (n, d) in ratios.items()}
    costs = {g.prefix: {c: units[c]*len(g.sites) for c in feasible[g.prefix]} for g in groups}
    order = sorted(feasible, key=lambda p: (len(feasible[p]), -len(neighbors[p]), p))
    lower = [0] * (len(order) + 1)
    for i in reversed(range(len(order))):
        lower[i] = lower[i+1] + min(costs[order[i]].values())

    chosen = shortest.copy()
    best = (sum(costs[p][c] for p, c in chosen.items()), len(set(chosen.values())))
    current = {}
    extra = dict.fromkeys(order, Decimal(0))
    remaining = 50000

    def search(i, total, used):
        nonlocal remaining, chosen, best
        if (total + lower[i], max(1, len(used))) >= best:
            return
        if i == len(order):
            best = (total, len(used))
            chosen = current.copy()
            return
        p = order[i]
        for c in sorted(feasible[p], key=lambda c: (costs[p][c], c not in used, reach[c], c)):
            if not remaining:
                break
            remaining -= 1
            extra[p] = reach[c] - reach[shortest[p]]
            if all(acceptable(gap - extra[p] - extra[q]) for q, gap in neighbors[p].items()):
                current[p] = c
                search(i+1, total + costs[p][c], used | {c})
            extra[p] = Decimal(0)

    search(0, 0, set())
    for a, b, left, right, tap in pairs:
        gap = _opposed_gap(a, b, catalog[chosen[a.prefix]], catalog[chosen[b.prefix]])
        if not acceptable(gap):
            raise ValueError("grouped screw selection violates opposing tip clearance")
        result["pairs"].append(dict(instances=[left, right], tap=tap, minimum_gap_mm=float(gap)))
    for g in groups:
        c = chosen[g.prefix]
        result["groups"].append(dict(prefix=g.prefix, code=c, quantity=len(g.sites),
                                     check=checks[g.prefix][c], trial=_trial(g, catalog[c])))
    if priced:
        result["total_cost"] = best[0] / scale
    result.update(status="review", optimized=remaining > 0, cost_compared=priced,
                  distinct_codes=len(set(chosen.values())))
    return result


@screening_only
def common_screws(groups: list[CounterboreJoint], min_opposed_gap_mm: float = 0) -> dict:
    """Screen the same catalog against different stacks in one assembly frame."""
    if type(min_opposed_gap_mm) not in (int, float) or not 0 <= min_opposed_gap_mm <= 1e6:
        raise ValueError("invalid minimum opposing tip gap")
    required = _d(min_opposed_gap_mm)
    if not 2 <= len(groups) <= 32 or sum(len(g.sites) for g in groups) > 512:
        raise ValueError("expected 2 to 32 groups and at most 512 mounting positions")
    first = groups[0]
    catalog = {o.code: o for o in first.options}
    if any(o.root_mm is None for o in catalog.values()):
        raise ValueError("common selection requires root_mm for every option")
    if len({g.prefix.casefold() for g in groups}) != len(groups):
        raise ValueError("unique gauge prefixes required")
    positions = []
    checks = {}
    for g in groups:
        if any(getattr(g, k) != getattr(first, k) for k in
               ("major_mm", "pitch_mm", "head_diameter_mm", "head_height_mm")):
            raise ValueError("thread size, pitch and head dimensions must agree")
        if {o.code: o for o in g.options} != catalog:
            raise ValueError("supply the same option codes, dimensions and prices in every group")
        for site in g.sites:
            if any(math.dist(site.entry_mm, point) < 1e-6 for point in positions):
                raise ValueError("duplicate mounting position across groups")
            positions.append(site.entry_mm)
        checks[g.prefix] = {o.code: _screen(g, o) for o in g.options}

    feasible = {g.prefix: [code for code in catalog if not checks[g.prefix][code]["failures"]]
                for g in groups}
    common = [code for code in catalog if all(code in codes for codes in feasible.values())]

    def cost(code, count):
        price = catalog[code].unit_cost
        return _d(price) * count if price is not None else None

    def choose(stacks, codes):
        priced = all(catalog[c].unit_cost is not None for c in codes)

        def rank(code):
            reserve = min(checks[g.prefix][code]["axial_budget"]["simultaneous"]["extra_um"]
                          for g in stacks)
            return (cost(code, 1) if priced else 0, -reserve, catalog[code].length_mm, code)

        return min(codes, key=rank, default=None)

    local = {g.prefix: choose([g], feasible[g.prefix]) for g in groups}
    opposed = []
    rejected = set()
    independent_ok = all(local.values())

    def acceptable(gap):
        return gap > 0 and gap >= required

    pairs = list(_opposed_through_sites(groups))
    for a, b, left, right, tap in pairs:
        gaps = {c: _opposed_gap(a, b, catalog[c], catalog[c]) for c in common}
        failed = [c for c, gap in gaps.items() if not acceptable(gap)]
        rejected.update(failed)
        independent_gap = None
        if local[a.prefix] and local[b.prefix]:
            gap = _opposed_gap(a, b, catalog[local[a.prefix]], catalog[local[b.prefix]])
            independent_gap = float(gap)
            independent_ok &= acceptable(gap)
        opposed.append(dict(instances=[left, right], tap=tap,
                            minimum_gaps_mm={c: float(v) for c, v in gaps.items()},
                            rejected=failed, independent_gap_mm=independent_gap))
    if required and not opposed:
        raise ValueError("minimum opposing tip gap requested but no opposing through-hole pair matched")
    common = [c for c in common if c not in rejected]
    selected = choose(groups, common)
    comparable = bool(selected) and all(catalog[c].unit_cost is not None
                                         for codes in feasible.values() for c in codes)
    premium = None
    if comparable and independent_ok:
        premium = cost(selected, len(positions)) - sum(cost(local[g.prefix], len(g.sites)) for g in groups)
    summaries = []
    for g in groups:
        rows = checks[g.prefix]
        summaries.append(dict(prefix=g.prefix, basis=g.basis, quantity=len(g.sites),
                              independent_code=local[g.prefix],
                              rejected={c: row["failures"] for c, row in rows.items() if row["failures"]},
                              selected_check=rows.get(selected),
                              trial=_trial(g, catalog[selected]) if selected else None))
    return dict(status="review" if selected else "conflict", geometry_only=True, production_release=False,
                quantity=len(positions), groups=summaries, common_codes=common, selected_code=selected,
                priced_common=bool(common) and all(catalog[c].unit_cost is not None for c in common),
                common_costs={c: float(v) if (v := cost(c, len(positions))) is not None else None for c in common},
                opposed_pairs=opposed, min_opposed_gap_mm=min_opposed_gap_mm,
                independent_geometry_ok=independent_ok,
                grouped_plan=_grouped_screws(groups, catalog, feasible, checks, pairs, acceptable) if pairs else None,
                premium_vs_independent=float(premium) if premium is not None else None,
                pending=["thread_identity_and_tolerances", "bearing_face_and_strength", "torque_and_retention",
                         "installation_access", "assembly_interference"])

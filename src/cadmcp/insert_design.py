"""Size a stepped hollow insert from interfaces, without a reference model."""
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .axial_insertion import InsertionBand
from .hollow_insert import integrate_profiles, profile_geometry
from .ir.common import Strict
from .insert_seat import InsertSeat, seat_review
from .tip_approach import TipApproach

Size = Annotated[float, Field(ge=.000001, le=100000)]
Loss = Annotated[float, Field(ge=0, le=100000)]


class InsertOpening(Strict):
    side: Literal["low_x", "high_x"]
    length_mm: Size
    diameter_gain_mm: Size


class ShaftPassage(Strict):
    shaft_max_mm: Size
    max_axis_offset_mm: Loss
    required_radial_gap_mm: Size
    diameter_increment_mm: Size


class EndChamfer(Strict):
    size_mm: Size
    maximum_mm: Size


class SpacerOffer(Strict):
    code: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9_.-]+$")
    length_mm: Size
    length_pm_mm: Size
    unit_cost: float = Field(ge=0, le=1e12)
    manufacturing_rank: int = Field(strict=True, ge=0)
    installation_rank: int = Field(strict=True, ge=0)


class SpacerStack(Strict):
    height_min_mm: Size
    height_max_mm: Size
    other_min_mm: Loss
    other_max_mm: Loss
    length_pm_mm: Size | None = None
    min_straight_mm: Size
    lengths_mm: list[Size] | None = Field(default=None, min_length=1, max_length=64)
    offers: list[SpacerOffer] | None = Field(default=None, min_length=1, max_length=64)
    required_height_margin_mm: Loss = 0

    def lengths(self):
        return [o.length_mm for o in self.offers] if self.offers else self.lengths_mm

    def deviation(self, index):
        return self.offers[index].length_pm_mm if self.offers else self.length_pm_mm

    @model_validator(mode="after")
    def bounds(self):
        if self.height_min_mm > self.height_max_mm or self.other_min_mm > self.other_max_mm:
            raise ValueError("reversed_stack_limits")
        if self.offers:
            if self.lengths_mm is not None or self.length_pm_mm is not None:
                raise ValueError("choose_offers_or_shared_length_limits")
            if len({o.code.casefold() for o in self.offers}) != len(self.offers):
                raise ValueError("duplicate_spacer_offer")
        elif not self.lengths_mm or self.length_pm_mm is None:
            raise ValueError("missing_spacer_length_limits")
        elif len(set(self.lengths_mm)) != len(self.lengths_mm):
            raise ValueError("duplicate_spacer_length")
        return self


class PilotSearch(Strict):
    diameter_increment_mm: Size
    play_reserve_mm: Loss
    gap_reserve_mm: Loss


class OuterChoice(Strict):
    diameters_mm: list[Size] = Field(min_length=1, max_length=3)
    unit_cost: float = Field(ge=0, le=1e12)


class InsertDesign(Strict):
    part: str = Field(min_length=1, max_length=80, pattern=r"\S")
    basis: str = Field(min_length=1, max_length=400, pattern=r"\S")
    outer: list[InsertionBand] = Field(min_length=1, max_length=3)
    bore_mm: Size | None = None
    passage: ShaftPassage | None = None
    opening: InsertOpening | None = None
    end_chamfer: EndChamfer | None = None
    locator_chamfer: EndChamfer | None = None
    axial_stack: SpacerStack | None = None
    bore_pm_mm: Loss
    outer_diameter_loss_mm: Loss
    bore_to_outer_offset_mm: Loss
    minimum_radial_wall_mm: Size
    approach: TipApproach | None = None
    seat: InsertSeat | None = None
    pilot_search: PilotSearch | None = None
    outer_choices: list[OuterChoice] | None = Field(default=None, min_length=2, max_length=64)

    @model_validator(mode="after")
    def check(self):
        if not self.part.isprintable():
            raise ValueError("invalid_insert_name")
        if (self.bore_mm is None) == (self.passage is None):
            raise ValueError("choose_bore_or_passage")
        for a, b in zip(self.outer, self.outer[1:]):
            if a.end_mm != b.start_mm or a.diameter_mm == b.diameter_mm:
                raise ValueError("require_contiguous_distinct_od_steps")
        if chamfer := self.locator_chamfer:
            if len(self.outer) != 2 or not self.seat or self.opening or self.end_chamfer:
                raise ValueError("locator_requires_two_bands_and_seat")
            if not chamfer.size_mm <= chamfer.maximum_mm <= self.seat.flange_edge_loss_mm:
                raise ValueError("locator_chamfer_exceeds_edge_allowance")
        if self.end_chamfer:
            if self.opening or len(self.outer) != 1 or self.seat:
                raise ValueError("four_chamfers_require_plain_spacer")
            if self.end_chamfer.size_mm > self.end_chamfer.maximum_mm:
                raise ValueError("chamfer_exceeds_maximum")
        if stack := self.axial_stack:
            if len(self.outer) != 1 or self.opening or self.seat or self.approach or self.outer_choices:
                raise ValueError("stack_requires_fixed_od_straight_spacer")
            start = _n(self.outer[0].start_mm)
            if _n(self.outer[0].end_mm)-start not in map(_n, stack.lengths()):
                raise ValueError("stack_must_include_original_length")
            if start+_n(max(stack.lengths())) > 100000:
                raise ValueError("stack_exceeds_coordinate_limit")
        if self.pilot_search:
            if (not self.locator_chamfer or not self.seat.shoulder or not self.seat.shoulder.pilot
                    or self.outer_choices or self.approach):
                raise ValueError("pilot_search_requires_locator_and_fit_without_choices_or_approach")
            if self.pilot_search.play_reserve_mm >= self.seat.shoulder.pilot.radial_play_limit_mm:
                raise ValueError("pilot_reserve_consumes_play_limit")
        if self.outer_choices:
            original = tuple(b.diameter_mm for b in self.outer)
            options = {tuple(c.diameters_mm) for c in self.outer_choices}
            if original not in options or len(options) != len(self.outer_choices):
                raise ValueError("require_unique_choices_including_original")
            for option in options:
                if len(option) != len(original) or any(
                        (a-b)*(c-d) <= 0 for a, b, c, d in zip(original, original[1:], option, option[1:])):
                    raise ValueError("preserve_outer_shoulder_order")
        if self.opening and _n(self.opening.length_mm) >= _n(self.outer[-1].end_mm)-_n(self.outer[0].start_mm):
            raise ValueError("opening_requires_straight_bore")
        return self


def _n(value):
    return Fraction(str(value))


def _passage_bore(p, pm):
    grid = _n(p.diameter_increment_mm)
    lower = _n(p.shaft_max_mm)+2*(_n(p.max_axis_offset_mm)+_n(p.required_radial_gap_mm))+pm
    return lower, -(-lower//grid)*grid


def _select_pilot(req):
    """Solve the two-land pilot on a zero-origin manufacturing grid."""
    from .insert_seat import _shoulder

    seat, search = req.seat, req.pilot_search
    corner, fit = seat.shoulder, seat.shoulder.pilot
    _, flange, neck = _shoulder(req.outer, seat)
    low = seat.stop_face == "low_x"
    entry = seat.min_bore[0 if low else -1]
    grid = _n(search.diameter_increment_mm)
    loss, pm = _n(req.outer_diameter_loss_mm), _n(req.bore_pm_mm)
    bore = _passage_bore(req.passage, pm)[1] if req.passage else _n(req.bore_mm)
    lower = dict(play=_n(fit.entry_bore_max_mm)+loss-2*(_n(fit.radial_play_limit_mm)-_n(search.play_reserve_mm)),
                 wall=bore+loss+pm+4*_n(req.locator_chamfer.maximum_mm)
                      +2*(_n(req.bore_to_outer_offset_mm)+_n(req.minimum_radial_wall_mm)))
    allowance = _n(seat.outer_diameter_gain_mm)+2*(_n(seat.max_axis_offset_mm)
                +_n(seat.required_radial_gap_mm)+_n(search.gap_reserve_mm))
    # Every seat band intersecting the final neck is traversed on axial entry.
    tightest = min(_n(b.diameter_mm) for b in seat.min_bore
                   if b.start_mm < neck.end_mm and neck.start_mm < b.end_mm)
    penalty = max(0, _n(corner.root_radius_max_mm)-_n(corner.entry_chamfer_min_mm))
    upper = dict(path=tightest-allowance, root=_n(entry.diameter_mm)-allowance-2*penalty)
    a, b = max(lower.values()), min(upper.values())
    first = -(-a//grid)
    last = min(b//grid, -(-_n(flange.diameter_mm)//grid)-1)
    review = dict(original_mm=neck.diameter_mm, selected_mm=None, request=search.model_dump(),
                  lower_mm={k: float(v) for k, v in lower.items()},
                  upper_mm={k: float(v) for k, v in upper.items()},
                  conflict_mm=float(max(0, a-b)), grid_interval_mm=None,
                  ranking="maximize_min_radial_margin_then_nearest_original_then_smaller")

    def blocked(reason):
        # Keep the original results for diagnosis only. Never compile the seed.
        seed = req.model_copy(update={"pilot_search": None})
        report, _ = size_insert(seed)
        review["diagnostic_basis"] = "original_neck_only"
        review["limiting_lower"] = [k for k, v in lower.items() if v == a]
        review["limiting_upper"] = [k for k, v in upper.items() if v == b]
        if reason == "pilot_no_grid_point":
            review["adjacent_grid_mm"] = [float((first-1)*grid), float(first*grid)]
        report["pilot_selection"] = review
        report["issues"].append(reason)
        return seed, report, None

    if first > last:
        if a >= _n(flange.diameter_mm):
            return blocked("pilot_exceeds_flange")
        return blocked("pilot_limits_conflict" if a > b else "pilot_no_grid_point")

    def trial(i):
        d = i*grid
        if _n(float(d)) != d:
            raise ValueError("pilot_grid_precision")
        bands = [neck.model_copy(update={"diameter_mm": float(d)}) if band is neck else band
                 for band in req.outer]
        candidate = req.model_copy(update={"outer": bands, "pilot_search": None})
        return candidate, *size_insert(candidate)

    # Inside these bounds only annular support can deteriorate as OD grows.
    _, report, profiles = trial(first)
    if not profiles:
        review["first_grid_issues"] = report["issues"]
        return blocked("pilot_fixed_interface_infeasible")
    lo, hi = first, last
    while lo < hi:
        mid = (lo+hi+1)//2
        if trial(mid)[2]:
            lo = mid
        else:
            hi = mid-1
    last = lo
    center = (a+b)//(2*grid)
    candidates = {first, last, max(first, min(last, center)), max(first, min(last, center+1))}
    original = _n(neck.diameter_mm)
    d = min((i*grid for i in candidates), key=lambda x: (-min(x-a, b-x), abs(x-original), x))
    selected, report, profiles = trial(d//grid)
    if not profiles:
        raise ValueError("pilot_grid_recheck_failed")
    review.update(selected_mm=float(d), grid_interval_mm=[float(first*grid), float(last*grid)],
                  grid_count=last-first+1, minimum_extra_radial_margin_mm=float(min(d-a, b-d)/2))
    report["pilot_selection"] = review
    return selected, report, profiles


def _select_length(req):
    stack = req.axial_stack
    reserve = _n(stack.required_height_margin_mm)
    end_loss = 2*_n(req.end_chamfer.maximum_mm) if req.end_chamfer else 0
    lo, hi = _n(stack.height_min_mm), _n(stack.height_max_mm)
    other_lo, other_hi = _n(stack.other_min_mm), _n(stack.other_max_mm)
    band = req.outer[0]
    start = _n(band.start_mm)
    original = _n(band.end_mm)-start
    rows, feasible = [], []
    for i, value in enumerate(stack.lengths()):
        pm = _n(stack.deviation(i))
        lower = max(lo+reserve-other_lo+pm, _n(stack.min_straight_mm)+pm+end_loss)
        upper = hi-reserve-other_hi-pm
        length = _n(value)
        low, high = other_lo+length-pm, other_hi+length+pm
        straight = length-pm-end_loss
        margins = {"stack_too_short": low-lo, "stack_too_tall": hi-high,
                   "straight_too_short": straight-_n(stack.min_straight_mm)}
        issues = [name for name, margin in margins.items() if margin < 0]
        margin = min(low-lo, hi-high)
        if 0 <= margin < reserve:
            issues.append("insufficient_height_margin")
        row = dict(length_mm=value, length_pm_mm=float(pm), height_interval_mm=[float(low), float(high)],
                   nominal_length_interval_mm=[float(lower), float(upper)] if lower <= upper else None,
                   min_straight_mm=float(straight), issues=issues, height_margin_mm=float(margin))
        priority = ()
        if stack.offers:
            offer = stack.offers[i]
            row.update(offer.model_dump())
            priority = (offer.unit_cost, offer.manufacturing_rank, offer.installation_rank)
        rows.append(row)
        if not issues:
            feasible.append((*priority, -margin, abs(length-original), i))
    index = min(feasible)[-1] if feasible else None
    review = dict(original_length_mm=float(original), choices=rows, selected_index=index,
                  required_height_margin_mm=stack.required_height_margin_mm,
                  scope="fixed_low_x_worst_case_serial_stack")
    if not stack.offers:
        review["nominal_length_interval_mm"] = rows[0]["nominal_length_interval_mm"]
    elif index is not None:
        review["selected_code"] = stack.offers[index].code
    if index is None:
        return req, dict(status="hold", production_release=False, designer="AI",
                         issues=["no_feasible_spacer_length"], stack_review=review), None
    end = start+_n(rows[index]["length_mm"])
    if _n(float(end)) != end:
        raise ValueError("stack_endpoint_precision")
    selected = req.model_copy(update={"outer": [band.model_copy(update={"end_mm": float(end)})]})
    report, profiles = _size_fixed(selected, length_pm=stack.deviation(index))
    report["stack_review"] = review
    return selected, report, profiles


def select_insert(req):
    """Solve the pilot grid or rank explicitly priced alternatives."""
    if req.pilot_search:
        return _select_pilot(req)
    if req.axial_stack:
        return _select_length(req)
    if not req.outer_choices:
        return req, *size_insert(req)
    original = [b.diameter_mm for b in req.outer]
    rows, accepted = [], []
    for i, option in enumerate(req.outer_choices):
        bands = [b.model_copy(update={"diameter_mm": d}) for b, d in zip(req.outer, option.diameters_mm)]
        candidate = req.model_copy(update={"outer": bands, "outer_choices": None})
        report, profiles = size_insert(candidate)
        row = dict(index=i, diameters_mm=option.diameters_mm, unit_cost=option.unit_cost,
                   issues=report["issues"].copy(), minimum_wall_mm=min(report["radial_wall_by_band_mm"]))
        if seat := report.get("seat_review"):
            if corner := seat.get("shoulder_review"):
                row.update(root_gap_mm=corner["radial_gap_mm"], root_margin_mm=corner["margin_mm"])
                if "max_radial_play_mm" in corner:
                    row.update(max_radial_play_mm=corner["max_radial_play_mm"],
                               min_engagement_mm=corner["min_engagement_mm"])
            path = seat["paths"][seat["entry"]]
            row.update(installation_gap_mm=path["worst_radial_gap_mm"],
                       installation_margin_mm=path["gap_margin_mm"],
                       support_lower_bound_mm2=seat["support_lower_bound_mm2"])
        rows.append(row)
        if original == option.diameters_mm:
            baseline = candidate, report, profiles
        if profiles:
            changes = sum(a != b for a, b in zip(original, option.diameters_mm))
            accepted.append(((option.unit_cost, changes, i), candidate, report, profiles))
    if accepted:
        key, selected, report, profiles = min(accepted, key=lambda item: item[0])
        index = key[2]
    else:
        selected, report, profiles = baseline
        report["issues"].append("no_feasible_outer_choice")
        index = None
    report["outer_selection"] = dict(original_mm=original, selected_index=index, choices=rows,
                                     ranking="feasible_then_unit_cost_changed_bands_input_order")
    return selected, report, profiles


def size_insert(req):
    if req.pilot_search:
        raise ValueError("use_select_insert_for_pilot_search")
    if req.axial_stack:
        raise ValueError("use_select_insert_for_axial_stack")
    if req.outer_choices:
        raise ValueError("use_select_insert_for_outer_choices")
    return _size_fixed(req)


def _size_fixed(req, *, length_pm=0):
    # Exact decimal input ratios keep the grid rounding and equality tests deterministic.
    pm, minimum = _n(req.bore_pm_mm), _n(req.minimum_radial_wall_mm)
    left, right = _n(req.outer[0].start_mm), _n(req.outer[-1].end_mm)
    low = req.opening and req.opening.side == "low_x"
    length = _n(req.opening.length_mm) if req.opening else 0
    gain = _n(req.opening.diameter_gain_mm) if req.opening else 0
    chamfer = req.locator_chamfer or req.end_chamfer
    edge = _n(chamfer.maximum_mm) if chamfer else 0
    limits = []
    for band in req.outer:
        # The closest end of every OD band sees its largest bore, even across a shoulder.
        distance = _n(band.start_mm)-left if low else right-_n(band.end_mm)
        extra = gain*(length-distance)/length if distance < length else 0
        limits.append(_n(band.diameter_mm)-_n(req.outer_diameter_loss_mm)-pm-extra-4*edge
                      -2*_n(req.bore_to_outer_offset_mm))
    upper = min(limits)-2*minimum
    report = dict(status="hold", designer="AI", production_release=False, issues=[],
                  max_nominal_bore_mm=float(upper), critical_outer_index=limits.index(min(limits)),
                  scope="fixed_axial_stations_parallel_axes_uniform_bore_deviation")
    if req.passage:
        p = req.passage
        lower, diameter = _passage_bore(p, pm)
        gap = (diameter-pm-_n(p.shaft_max_mm))/2-_n(p.max_axis_offset_mm)
        report.update(min_nominal_bore_mm=float(lower), worst_radial_gap_mm=float(gap))
        if lower > upper:
            report["issues"].append("no_clearance_wall_solution")
        elif diameter > upper:
            report["issues"].append("diameter_grid_exceeds_wall_limit")
    else:
        diameter = _n(req.bore_mm)
        if diameter > upper:
            report["issues"].append("minimum_wall_not_met")
    if diameter <= pm:
        report["issues"].append("nonpositive_min_bore")
    if edge:
        straight = right-left-2*edge-_n(length_pm)
        report["end_review"] = dict(min_straight_mm=float(straight),
                                    min_flat_width_mm=float((min(limits)-diameter)/2),
                                    maximum_chamfer_mm=float(edge))
        if req.locator_chamfer:
            flange, neck = sorted(req.outer, key=lambda band: -band.diameter_mm)
            flange_land = _n(flange.end_mm)-_n(flange.start_mm)-2*edge
            neck_land = _n(neck.end_mm)-_n(neck.start_mm)-edge
            report["end_review"].update(min_flange_land_mm=float(flange_land),
                                        min_neck_land_mm=float(neck_land))
            if min(flange_land, neck_land) <= 0:
                report["issues"].append("locator_chamfers_consume_land")
        if straight <= 0:
            report["issues"].append("chamfers_consume_straight")
    if diameter+gain+2*edge > 100000:
        report["issues"].append("bore_out_of_range")
    report["required_outer_diameter_by_band_mm"] = [
        float(_n(band.diameter_mm)+diameter+2*minimum-limit) for band, limit in zip(req.outer, limits)]
    report.update(trial_bore_mm=float(diameter),
                  radial_wall_by_band_mm=[float((limit-diameter)/2) for limit in limits])
    if req.seat:
        report["seat_review"] = seat_review(req)
        report["issues"].extend(report["seat_review"]["issues"])
    if report["issues"]:
        return report, None
    if chamfer:
        cut = _n(chamfer.size_mm)

        def radii(d, sign):
            radius = d/2
            tip = radius+sign*cut
            return [(float(x), float(r)) for x, r in (
                (left, tip), (left+cut, radius), (right-cut, radius), (right, tip))]

        if req.locator_chamfer:
            # Traverse from the flange face. The inside shoulder corner stays square.
            reverse = flange is req.outer[-1]
            x, direction = (right, -1) if reverse else (left, 1)
            f, n = _n(flange.diameter_mm)/2, _n(neck.diameter_mm)/2
            span, total = _n(flange.end_mm)-_n(flange.start_mm), right-left
            outer = [(float(x+direction*t), float(r)) for t, r in (
                (0, f-cut), (cut, f), (span-cut, f), (span, f-cut),
                (span, n), (total-cut, n), (total, n-cut))]
            if reverse:
                outer.reverse()
        else:
            outer = radii(_n(req.outer[0].diameter_mm), -1)
        bore = radii(diameter, 1)
        report["bore_x_diameter_mm"] = [(x, 2*r) for x, r in bore]
        return report, integrate_profiles(outer, bore)
    bore = [(left, diameter), (right, diameter)]
    if req.opening:
        if low:
            bore[:1] = [(left, diameter+gain), (left+length, diameter)]
        else:
            bore[1:] = [(right-length, diameter), (right, diameter+gain)]
    points = [(float(x), float(d)) for x, d in bore]
    report["bore_x_diameter_mm"] = points
    return report, profile_geometry(req.outer, points)

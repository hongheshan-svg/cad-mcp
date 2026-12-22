"""Straight bushings: derive bilateral fit windows and screen full-length stock."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ir.resolve import MIN_SHAFT_BORE_WALL_MM
from .ring_plate import RingFile
from .selection import SelectionCheck, SelectionOption, SelectionReview, SelectionValue, compare_selection

Size = Annotated[float, Field(strict=True, ge=.000001, le=1000000, allow_inf_nan=False)]
Offset = Annotated[float, Field(strict=True, ge=0, le=1000000, allow_inf_nan=False)]
Money = Annotated[int, Field(strict=True, ge=0, le=10**9)]


class Limits(Strict):
    low: Offset
    high: Offset

    @model_validator(mode="after")
    def ordered(self):
        if self.high < self.low:
            raise ValueError("reversed limits")
        return self


class SleeveFit(Strict):
    """All clearances are diametral. All bilateral spreads are half-widths."""
    basis: Label
    shaft: Limits
    housing: Limits
    bore_clearance: Limits
    seat_clearance: Limits
    bore_pm: Size
    outside_pm: Size
    length_mm: Size
    length_pm: Size
    axis_offset_max: Offset
    min_wall: Size
    nominal_grid_mm: Size

    @model_validator(mode="after")
    def physical(self):
        if self.shaft.low <= 0 or self.housing.low <= 0 or self.length_pm >= self.length_mm:
            raise ValueError("invalid mating diameter or length")
        return self


class SleeveRoute(Strict):
    code: Label
    basis: Label
    material: Label
    form: Literal["bar", "tube"]
    outside_min: Size
    inside_max: Offset
    outside_offset_max: Offset
    bore_offset_max: Offset
    outside_cleanup_radial: Offset
    bore_cleanup_radial: Offset
    usable_length: Size
    facing_each_end: Offset
    kerf: Offset
    bar_minor: Money | None = None
    setup_minor: Money | None = None
    processing_each_minor: Money | None = None
    installation_each_minor: Money | None = None
    service_each_minor: Money | None = None
    checks: dict[Label, SelectionCheck] = Field(default_factory=dict, max_length=8)
    residual_risk: SelectionValue | None = None
    manufacturing_difficulty: SelectionValue | None = None
    installation_difficulty: SelectionValue | None = None

    @model_validator(mode="after")
    def blank(self):
        if self.inside_max >= self.outside_min or (self.form == "tube") != bool(self.inside_max):
            raise ValueError("stock form and diameters disagree")
        if self.form == "bar" and (self.bore_offset_max or self.bore_cleanup_radial):
            raise ValueError("a solid bar has no starting bore")
        if set(self.checks) - {"function", "interface", "manufacturable", "installable", "safety"}:
            raise ValueError("unknown route check")
        return self


class SleeveBatch(Strict):
    quantity: int = Field(strict=True, ge=1, le=100000)
    basis: Label
    cost_basis: Label
    routes: list[SleeveRoute] = Field(min_length=1, max_length=48)


class SleeveSource(Strict):
    step: RingFile
    solid_index: int = Field(strict=True, ge=0, le=100000)


class SleeveRequest(Strict):
    name: Label
    number: Label
    title: Label
    material: Label
    material_basis: Label
    material_density_kg_m3: Size | None = None
    mode: Literal["reproduce", "design", "redesign"]
    source: SleeveSource | None = None
    fit: SleeveFit | None = None
    batch: SleeveBatch | None = None

    @model_validator(mode="after")
    def scope(self):
        if (self.mode != "design") != bool(self.source):
            raise ValueError("reproduction and redesign require a STEP source, new design does not")
        if self.mode != "reproduce" and not self.fit or self.batch and not self.fit:
            raise ValueError("fit limits required for design or stock review")
        return self


def _d(value):
    return Decimal(str(value))


def _snap(value, grid, rounding):
    return (value/grid).to_integral_value(rounding=rounding) * grid


def _dimensions(inner, outer, length):
    return dict(inner_mm=float(inner), outer_mm=float(outer), length_mm=float(length))


def _assess(fit, inner, outer, length):
    il, iu = inner-_d(fit.bore_pm), inner+_d(fit.bore_pm)
    ol, ou = outer-_d(fit.outside_pm), outer+_d(fit.outside_pm)
    bore = il-_d(fit.shaft.high), iu-_d(fit.shaft.low)
    seat = _d(fit.housing.low)-ou, _d(fit.housing.high)-ol
    wall = (ol-iu)/2-_d(fit.axis_offset_max)
    problems = []
    for name, pair, allowed in (("bore", bore, fit.bore_clearance), ("seat", seat, fit.seat_clearance)):
        if pair[0] < _d(allowed.low) or pair[1] > _d(allowed.high):
            problems.append(name + "_clearance")
    if wall < _d(fit.min_wall):
        problems.append("min_wall")
    if length != _d(fit.length_mm):
        problems.append("length_nominal")
    return dict(**_dimensions(inner, outer, length), bore_limits_mm=[float(il), float(iu)],
                outside_limits_mm=[float(ol), float(ou)], bore_gap_mm=list(map(float, bore)),
                seat_gap_mm=list(map(float, seat)), worst_wall_mm=float(wall), problems=problems)


def _derive(fit):
    grid = _d(fit.nominal_grid_mm)
    # Invert both clearance stacks, including the production spreads.
    imin = _d(fit.shaft.high) + _d(fit.bore_clearance.low) + _d(fit.bore_pm)
    imax = _d(fit.shaft.low) + _d(fit.bore_clearance.high) - _d(fit.bore_pm)
    omin = _d(fit.housing.high) - _d(fit.seat_clearance.high) + _d(fit.outside_pm)
    omax = _d(fit.housing.low) - _d(fit.seat_clearance.low) - _d(fit.outside_pm)
    required = 2*(_d(fit.min_wall)+_d(fit.axis_offset_max)) + _d(fit.bore_pm)+_d(fit.outside_pm)
    required = max(required, 2*_d(MIN_SHAFT_BORE_WALL_MM))
    lo_i, lo_o, spread = (_snap(x, grid, ROUND_CEILING) for x in (imin, omin, required))
    hi_i, hi_o = (_snap(x, grid, ROUND_FLOOR) for x in (imax, omax))
    windows = dict(inner_mm=[float(lo_i), float(hi_i)], outer_mm=[float(lo_o), float(hi_o)],
                   min_diameter_difference_mm=float(spread))
    if lo_i > hi_i or lo_o > hi_o or hi_o-lo_i < spread:
        return windows, None
    # Largest equal grid margin to both fit boundaries, while meeting wall.
    margin = _snap(min(hi_i-lo_i, hi_o-lo_o, hi_o-lo_i-spread)/2, grid, ROUND_FLOOR)
    inner = _snap((lo_i+hi_i)/2, grid, ROUND_FLOOR)
    outer = _snap((lo_o+hi_o)/2, grid, ROUND_CEILING)
    inner = min(inner, hi_o-margin-spread)
    outer = max(outer, inner+spread)
    result = _assess(fit, inner, outer, _d(fit.length_mm))
    if result["problems"]:
        raise ValueError("internal fit verification failed")
    windows["common_margin_mm"] = float(margin)
    return windows, result


def _review_batch(req, target):
    batch, fit = req.batch, req.fit
    options, rows = [], []
    for route in batch.routes:
        problems = []
        outside = ((_d(route.outside_min)-_d(target["outside_limits_mm"][1]))/2
                   - _d(route.outside_offset_max)-_d(route.outside_cleanup_radial))
        inside = None
        if route.form == "tube":
            inside = ((_d(target["bore_limits_mm"][0])-_d(route.inside_max))/2
                      - _d(route.bore_offset_max)-_d(route.bore_cleanup_radial))
        if route.material != req.material:
            problems.append("material")
        if outside < 0:
            problems.append("outside_cleanup")
        if inside is not None and inside < 0:
            problems.append("bore_cleanup")
        pitch = _d(fit.length_mm)+_d(fit.length_pm)+2*_d(route.facing_each_end)+_d(route.kerf)
        count = int(_d(route.usable_length)//pitch)
        if not count:
            problems.append("usable_length")
        bars = (batch.quantity+count-1)//count if count else None
        costs = dict(stock=None if bars is None or route.bar_minor is None else route.bar_minor * bars,
                     setup=route.setup_minor)
        for key in ("processing", "installation", "service"):
            cost = getattr(route, key+"_each_minor")
            costs[key] = None if cost is None else batch.quantity*cost
        total = None if None in costs.values() else SelectionValue(value=sum(costs.values()), evidence=route.basis)
        checks = dict(route.checks, stock_geometry=SelectionCheck(
            status="fail" if problems else "pass", evidence=", ".join(problems) or "stock cleanup and cut yield"))
        options.append(SelectionOption(model=route.code, source=route.basis, checks=checks,
                                       residual_risk=route.residual_risk, total_cost_minor=total,
                                       manufacturing_difficulty=route.manufacturing_difficulty,
                                       installation_difficulty=route.installation_difficulty))
        rows.append(dict(code=route.code, outside_margin_mm=float(outside),
                         bore_margin_mm=None if inside is None else float(inside), cut_pitch_mm=float(pitch),
                         pieces_per_bar=count, bars=bars, costs_minor=costs, problems=problems))
    review = compare_selection(SelectionReview(basis=batch.basis, cost_basis=batch.cost_basis,
                               safety_checks=["safety", "stock_geometry"], options=options))
    return dict(quantity=batch.quantity, lots=rows, review=review)


def plan(req: SleeveRequest, source=None):
    result = dict(mode=req.mode, source=source, target=None, holds=[], purchase_authorized=False,
                  strength_verified=False, production_release=False)
    dims = None
    if req.source:
        if not source or not source["whole_length_verified"] or source["step_sha256"] != req.source.step.sha256 or (
                source["solid_index"] != req.source.solid_index):
            raise ValueError("source does not match inspected solid")
        dims = tuple(_d(round(source[k], 9)) for k in ("inner_mm", "outer_mm", "length_mm"))
    elif source is not None:
        raise ValueError("unexpected source")
    if req.fit:
        if dims:
            result["before"] = _assess(req.fit, *dims)
        if req.mode == "reproduce":
            target = result["before"]
        else:
            result["windows"], target = _derive(req.fit)
        if not target:
            result["holds"].append("infeasible_clearances_or_wall")
            return result
        if target["problems"]:
            result["holds"].extend(target["problems"])
            return result
        if req.batch:
            result["batch"] = _review_batch(req, target)
    else:
        target = _dimensions(*dims)
    result["target"] = target
    return result

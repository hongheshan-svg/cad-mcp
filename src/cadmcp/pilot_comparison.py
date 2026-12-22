"""Compare joint blind-pilot alternatives using one shared set of constraints."""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .slot_layout import Allowance, Length, Position, _d
from .tap_process import TapProcess

SiteID = Annotated[int, Field(strict=True, ge=0)] | Annotated[str, Field(strict=True, pattern=r"\S")]
Evidence = Annotated[str, Field(pattern=r"\S", max_length=1024)]


class PilotBudget(Strict):
    tap_process: TapProcess
    pilot_shortfall_mm: Allowance
    pilot_excess_mm: Allowance
    thread_excess_mm: Allowance


class PilotRequirement(Strict):
    site: SiteID
    tap: Evidence
    entry_mm: tuple[Position, Position, Position]
    min_wall_mm: Length
    budget: PilotBudget | None = None


class PilotSetting(Strict):
    site: SiteID
    new_straight_mm: Length


class PilotChoice(Strict):
    name: Evidence
    settings: list[PilotSetting] = Field(min_length=1, max_length=128)
    total_cost: Allowance | None = None
    setups: int | None = Field(default=None, strict=True, ge=0)
    installation_minutes: Allowance | None = None


class DepthGrid(Strict):
    """One programmable setting shared by the listed pilot sites."""
    sites: list[SiteID] = Field(min_length=1, max_length=128)
    step_mm: Length = Field(ge=1e-6)
    max_cut_mm: Length = Field(description="包含底孔正偏差的直段深度上限，不含钻尖")


class PilotComparison(Strict):
    basis: Evidence
    comparison_basis: Evidence | None = None
    diagnostic_only: bool = Field(default=True, strict=True)
    requirements: list[PilotRequirement] = Field(min_length=1, max_length=128)
    options: list[PilotChoice] = Field(default_factory=list, max_length=16)
    search: list[DepthGrid] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def comparable(self):
        ids = {r.site for r in self.requirements}
        if len(ids) != len(self.requirements) or len(ids)*len(self.options) > 128:
            raise ValueError("expected distinct sites and at most 128 combined settings")
        if self.search:
            keys = [k for grid in self.search for k in grid.sites]
            if self.options or len(keys) != len(ids) or set(keys) != ids:
                raise ValueError("search must replace options and partition all registered sites")
            if any(r.budget is None for r in self.requirements):
                raise ValueError("automatic pilot generation requires a process budget for every site")
        elif len(self.options) < 2:
            raise ValueError("provide at least two options or a depth search")
        if len({o.name.strip() for o in self.options}) != len(self.options):
            raise ValueError("duplicate pilot option name")
        for o in self.options:
            if len(o.settings) != len(ids) or {s.site for s in o.settings} != ids:
                raise ValueError("every option must cover exactly the same registered sites")
            if not self.comparison_basis and any(v is not None for v in (o.total_cost, o.setups, o.installation_minutes)):
                raise ValueError("supply a common cost, manufacture and installation basis")
        return self


def _evaluate(study, option, envelopes, run):
    settings = {s.site: s.new_straight_mm for s in option.settings}
    margins, pending, issues, depths, budgets = [], [], [], {}, []
    for req in study.requirements:
        key, budget = req.site, req.budget
        depth = _d(settings[key])
        depths[key] = float(depth)
        if not budget:
            pending.append(key)
            continue
        depths[key] = float(depth + _d(budget.pilot_excess_mm))
        if depths[key] > 1e6:
            raise ValueError("trial depth including excess exceeds geometry range")
        available = depth - _d(budget.pilot_shortfall_mm) - _d(envelopes[key].depth_mm) - _d(budget.thread_excess_mm)
        check = budget.tap_process.budget(available)
        budgets.append(dict(site=key, pilot_shortfall_mm=budget.pilot_shortfall_mm,
                            pilot_excess_mm=budget.pilot_excess_mm, thread_excess_mm=budget.thread_excess_mm,
                            **check))
        margins.append(dict(site=key, kind="tap_reserve", margin_mm=check["margin_mm"]))
        if check["margin_mm"] <= 1e-5:
            issues.append(dict(site=key, reason="insufficient_tap_reserve"))

    cuts = run(depths) if all(
        depths[b["site"]] > envelopes[b["site"]].depth_mm+b["thread_excess_mm"]+1e-5
        for b in budgets) else []
    if not cuts or any(part["status"] != "screened" for part in cuts):
        issues.append(dict(reason="joint_cut_not_screened"))
    measured = {}
    for part in cuts:
        for change in part["changes"]:
            measured[change["site"]] = change
    for req in study.requirements:
        row = measured.get(req.site)
        if (not row or row["status"] != "above_supplied_limit"
                or not math.isfinite(row["nearest_mm"]) or row["nearest_mm"] <= req.min_wall_mm+1e-5):
            issues.append(dict(site=req.site, reason="wall_not_verified"))
        else:
            margins.append(dict(site=req.site, kind="wall", margin_mm=row["nearest_mm"]-req.min_wall_mm))
    margin = min(m["margin_mm"] for m in margins) if not issues and not pending else None
    limiting = [m for m in margins if margin is not None and m["margin_mm"]-margin <= 1e-5]
    return dict(**option.model_dump(), trials=cuts, tap_budgets=budgets, missing_budget_sites=pending,
                issues=issues, weakest_margin_mm=margin, limiting=limiting)


def _generate(study, envelopes, schedule):
    """Generate non-shortening depths on a zero-based grid, without materializing a large product."""
    by_id = {r.site: r.budget for r in study.requirements}
    grids, counts, bounds = [], [], []
    eps = _d(1e-5)
    for grid in study.search:
        step = _d(grid.step_mm)
        original = {_d(schedule[k].drill_depth_mm) for k in grid.sites}
        if len(original) != 1:
            raise ValueError("a common setting requires equal original straight depths")
        current, = original
        floor = max(_d(envelopes[k].depth_mm) + _d(by_id[k].thread_excess_mm)
                    + _d(by_id[k].pilot_shortfall_mm) + by_id[k].tap_process.required()
                    for k in grid.sites)
        ceiling = _d(grid.max_cut_mm) - max(_d(by_id[k].pilot_excess_mm) for k in grid.sites)
        retain = current > floor+eps
        if retain:
            first = current
            count = int(first <= ceiling)
        else:
            low = max(floor+eps, current+2*eps)
            first = (low//step+1)*step
            count = max(0, int(ceiling//step-first//step)+1)
        grids.append(dict(sites=grid.sites, original_mm=float(current), required_mm=float(floor),
                          nominal_ceiling_mm=float(ceiling), step_mm=grid.step_mm,
                          first_mm=float(first) if count else None, count=count, retain=retain and bool(count)))
        counts.append(count)
        bounds.append((first, step))
    total = math.prod(counts)
    cap = min(16, 128//len(study.requirements))
    options = []
    for i in range(min(cap, total)):
        # Sample distinct mixed-radix indices without materializing the product.
        # Only a complete enumeration can select an option for review.
        index = i if total <= cap else i*(total-1)//max(1, cap-1)
        settings = []
        for grid, count, (first, step) in zip(study.search, counts, bounds, strict=True):
            index, offset = divmod(index, count)
            depth = float(first+step*offset)
            settings.extend(PilotSetting(site=k, new_straight_mm=depth) for k in grid.sites)
        options.append(PilotChoice(name=f"grid-{i+1}", settings=settings))
    return options, dict(grids=grids, combinations=str(total), evaluated=len(options), exhaustive=total <= cap)


def compare_pilots(study, envelopes, run, holds, schedule=None):
    """Use weakest axial/geometry surplus first. Resolve ties only with complete evidence."""
    options, generation = study.options, None
    holds = list(holds)
    if study.search:
        options, generation = _generate(study, envelopes, schedule)
        if not options:
            holds.append("empty_depth_window")
        elif not generation["exhaustive"]:
            holds.append("partial_depth_search")
    rows = [_evaluate(study, option, envelopes, run) for option in options]
    if study.diagnostic_only:
        holds.append("diagnostic_only")
    if any(row["missing_budget_sites"] for row in rows):
        holds.append("missing_process_budget")
    eligible = [row for row in rows if row["weakest_margin_mm"] is not None]
    if not eligible:
        holds.append("no_screened_option")
    if eligible:
        best = max(row["weakest_margin_mm"] for row in eligible)
        eligible = [row for row in eligible if best-row["weakest_margin_mm"] <= 1e-5]
        for key in ("total_cost", "setups", "installation_minutes"):
            if len(eligible) == 1:
                break
            if any(row[key] is None for row in eligible):
                holds.append("missing_"+key)
                break
            least = min(row[key] for row in eligible)
            eligible = [row for row in eligible if row[key] == least]
        if len(eligible) > 1 and not holds:
            holds.append("tied_options")
    selected = eligible[0]["name"] if not holds else None
    return dict(options=rows, generation=generation, holds=holds, selected_for_review=selected, basis=study.basis,
                comparison_basis=study.comparison_basis, production_release=False)

"""Compare a common tap and a common depth setting on opposed blind holes."""
from dataclasses import replace
from decimal import ROUND_CEILING
import re

from pydantic import Field, model_validator

from .errors import CadError
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .rules import check_part
from .slot_layout import Allowance, Length, _d
from .tap_process import TapProcess


class TapOption(Strict):
    tool: str = Field(min_length=1, max_length=128)
    thread: str = Field(min_length=1, max_length=64)
    material: str = Field(min_length=1, max_length=128)
    pilot_mm: tuple[Length, Length]
    max_full_thread_mm: Length
    process: TapProcess
    total_cost: Allowance | None = None


class OpposedTrial(Strict):
    drawing: DrawingSpec
    parameter: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    reserve_margin_mm: Allowance
    wall_margin_mm: Allowance
    cost_basis: str | None = Field(default=None, max_length=512)
    options: list[TapOption] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_options(self):
        ids = [o.tool.strip() for o in self.options]
        if not all(ids) or len(set(ids)) != len(ids):
            raise ValueError("unique nonblank tool identifiers required")
        if any(o.pilot_mm[0] > o.pilot_mm[1] for o in self.options):
            raise ValueError("unordered tap pilot range")
        if any(o.total_cost is not None for o in self.options) and not (self.cost_basis or "").strip():
            raise ValueError("provide a common total cost basis for both sides")
        return self


def compare_taps(part, holes, setups, sides):
    from .drill_limits import screen_drill_limits

    request, peer = setups
    trial = request.opposed_trial
    key = trial.parameter
    views = {v.type for v in trial.drawing.views}
    if (trial.drawing.model != part.name or not trial.drawing.hole_callouts
            or any(h.face not in views for h in holes)):
        raise ValueError("matching drawing with both tap entry views and hole callouts required")
    if any("thread_depth_error" in s["pending"] for s in sides):
        raise ValueError("both thread depth errors required for tool comparison")
    data = part.model_dump(mode="json")
    original = data["parameters"].pop(key, None)
    features = [f for f in data["features"] if f.get("name") in {h.name for h in holes}]
    if (type(original) not in (float, int) or len(features) != 2
            or any(f.pop("depth", None) != key for f in features) or re.search(rf"\b{key}\b", str(data))):
        raise ValueError("both pilots must share a dedicated numeric depth parameter")
    for f in features:
        f["depth"] = key
    data["name"] += "_PairTrial"
    data["part_no"] += "-PAIR-TRIAL"
    step = _d(request.opposed.increment_mm)
    rows, specs = [], {}
    for option in trial.options:
        issues = []
        row = dict(tool=option.tool, total_cost=option.total_cost, basis=option.process.basis, issues=issues)
        rows.append(row)
        if option.material != part.material:
            issues.append("material")
        if any(h.size_label != option.thread for h in holes):
            issues.append("thread")
        if any(r.cutter_mm[0] < option.pilot_mm[0] or r.cutter_mm[1] > option.pilot_mm[1] for r in setups):
            issues.append("pilot_range")
        if any(s["thread_depth_mm"][1] > option.max_full_thread_mm for s in sides):
            issues.append("full_thread_capacity")
        if issues:
            continue
        tool = option.process
        test = request.model_copy(update=dict(opposed_trial=None, tap_process=tool,
                                  opposed=request.opposed.model_copy(update=dict(tap_process=tool))))
        minimum = max(_d(s["thread_depth_mm"][1]) + tool.required(r.min_tap_reserve_mm)
                      + _d(trial.reserve_margin_mm) + _d(original) - _d(s["straight_depth_mm"][0])
                      for s, r in zip(sides, setups, strict=True))
        depth = (max(_d(original), minimum)/step).to_integral_value(rounding=ROUND_CEILING)*step
        row.update(depth_mm=float(depth), change_mm=float(depth-_d(original)))
        data["parameters"][key] = float(depth)
        try:
            spec = PartSpec.model_validate(data)
            resolved = resolve_part(spec)
            check = screen_drill_limits(spec, holes[0].name, test)
        except (CadError, ValueError) as exc:
            issues.append("invalid_trial")
            row["reason"] = str(exc)[:300]
            continue
        row["wall_margin_mm"] = check["wall_margin_mm"]
        row["tap_margins_mm"] = [s["tap_budget"]["margin_mm"] for s in check["sides"]]
        issues.extend(check["issues"] + check["pending"])
        if check["wall_margin_mm"] < trial.wall_margin_mm-1e-9:
            issues.append("wall_margin")
        if min(row["tap_margins_mm"]) < trial.reserve_margin_mm-1e-9:
            issues.append("tap_margin")
        # The operating error budget is not a new drawing tolerance. Envelope
        # the check only, preserving even parameterized deviations on the copy.
        limits = {h.name: r for h, r in zip(holes, setups, strict=True)}
        checked = []
        for hole in resolved.holes:
            if setup := limits.get(hole.name):
                changes = {}
                for field, error in (("pilot_depth_tolerance", setup.depth_error_mm),
                                     ("thread_depth_tolerance", setup.thread_error_mm)):
                    if error:
                        lo, hi = getattr(hole, field) or (0., 0.)
                        changes[field] = (min(lo, -error), max(hi, error))
                hole = replace(hole, **changes)
            checked.append(hole)
        findings = check_part(replace(resolved, holes=checked))
        row["warnings"] = sorted({f["rule"] for f in findings if f["severity"] == "warning"})
        if any(f["severity"] == "error" for f in findings):
            issues.append("part_rules")
        if not issues:
            specs[option.tool] = (spec, check, findings)
    eligible = [row for row in rows if not row["issues"]]
    ranked = bool(eligible) and all(row["total_cost"] is not None for row in eligible)
    result = dict(options=rows, cost_basis=trial.cost_basis, cost_ranked=ranked, selected=None,
                  reserve_margin_mm=trial.reserve_margin_mm, wall_margin_mm=trial.wall_margin_mm,
                  production_release=False)
    if ranked or len(eligible) == 1:
        best = min(eligible, key=lambda row: (row["total_cost"], row["change_mm"], row["tool"]))
        spec, check, findings = specs[best["tool"]]
        drawing = trial.drawing.for_trial(spec.name, "AI 对钻试算，另核实刀具、其他切除及原技术要求，禁止投产。")
        result["selected"] = dict(tool=best["tool"], axial=check, findings=findings,
                                  part_spec=spec.model_dump(mode="json", exclude_none=True),
                                  drawing_spec=DrawingSpec.model_validate(drawing.model_dump()).model_dump(
                                      mode="json", exclude_none=True))
    return result

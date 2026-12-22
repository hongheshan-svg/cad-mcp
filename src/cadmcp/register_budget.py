"""Radial tolerance budgets at a register, independent of the CAD adapter."""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from .ir import PartSpec
from .ir.flange import resolved_flange
from .ir.resolve import resolve_part

Distance = Annotated[float, Field(strict=True, ge=0, le=1e6, allow_inf_nan=False)]
Diameter = Annotated[float, Field(strict=True, gt=0, le=1e6, allow_inf_nan=False)]


class HoleBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_diameter_mm: Diameter | None = Field(None, description="止口端最大孔口包络直径，外侧孔使用根部导孔直径")
    position_radial_mm: Distance | None = Field(None, description="孔心相对共同基准的最大径向位移，非直径值")


class RegisterBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hub_min_mm: Diameter | None = None
    hub_max_mm: Diameter | None = None
    hub_offset_radial_mm: Distance | None = Field(None, description="止口轴相对共同基准的最大径向偏移")
    tip_chamfer_max_mm: Distance | None = Field(None, description="实心止口端倒角最大径向尺寸，环形止口根部不适用")
    required_gap_mm: Distance | None = Field(None, description="项目要求的最小径向净距")
    groups: dict[str, HoleBudget] = Field(default_factory=dict, max_length=256)


def _lower(value):
    # Don't turn a microscopic overlap into a positive clearance.
    return math.floor(value*1e9)/1e9


def register_budget(draft, budget=None):
    """Bound only the hole-to-register clearance. Never infer a fit from a PDF."""
    if budget is None and not any(f.get("name") == "Register" for f in draft["part"]["features"]):
        return None
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    shape = resolved_flange(part)
    if not shape:
        if budget is None:
            return None
        raise ValueError("expected a supported register flange")
    request = RegisterBudget.model_validate({} if budget is None else budget)
    inside = shape["bore"] is None
    groups = [h for h in part.holes if inside or h.face == "bottom"]
    if set(request.groups) - {h.name for h in groups}:
        raise ValueError("unknown or inapplicable register hole group")
    review = draft.get("source_review", {})
    candidates = [v["register_candidate"] for v in review.get("pdf_limits", ()) if v.get("register_candidate")]
    pdf_limits = candidates[0]["diameter_range_mm"] if len(candidates) == 1 else None
    lo, hi = request.hub_min_mm, request.hub_max_mm
    if (lo is None) != (hi is None):
        raise ValueError("supply both hub diameter limits")
    missing = []
    issues = []
    if lo is None:
        missing.extend(["hub_min_mm", "hub_max_mm"])
        lo, hi = pdf_limits or [2*shape["hub"]]*2
        basis = "pdf_candidate" if pdf_limits else "nominal"
    else:
        basis = "provided"
        if pdf_limits and (lo > pdf_limits[0] or hi < pdf_limits[1]):
            issues.append("provided_range_excludes_pdf_candidate")
    nose = shape["sizes"][2]
    if not inside and request.tip_chamfer_max_mm is not None:
        raise ValueError("tip chamfer does not govern external pilot clearance at the root")
    if inside:
        if request.tip_chamfer_max_mm is None:
            missing.append("tip_chamfer_max_mm")
        elif request.tip_chamfer_max_mm < nose:
            raise ValueError("maximum chamfer is smaller than the model")
        else:
            nose = request.tip_chamfer_max_mm
    inner_tip = 0. if inside else shape["bore"]+shape["sizes"][4]
    if (lo > hi or lo/2 <= inner_tip+nose or hi/2 >= shape["plate"]-shape["sizes"][1]
            or nose >= shape["total"]-part.thickness):
        raise ValueError("invalid register limits or chamfer")
    if request.hub_offset_radial_mm is None:
        missing.append("hub_offset_radial_mm")
    if request.required_gap_mm is None:
        missing.append("required_gap_mm")
    common_missing = set(missing) - {"required_gap_mm"}
    sleeves = {w["target"]: w["diameter_mm"] for w in draft.get("sleeve_walls", ())}
    rows = []
    for h in groups:
        bounds = request.groups.get(h.name, HoleBudget())
        prefix = f"groups.{h.name}."
        if bounds.max_diameter_mm is None:
            missing.append(prefix+"max_diameter_mm")
        if bounds.position_radial_mm is None:
            missing.append(prefix+"position_radial_mm")
        for inst in h.instances:
            target = f"{h.name}[{inst.index}]"
            radius = math.dist(inst.uv, shape["center"])
            envelope = max(h.max_dia if inside else h.drill, sleeves.get(target, 0.))
            diameter = bounds.max_diameter_mm
            if diameter is not None and diameter < envelope:
                raise ValueError(f"{target}: maximum diameter below the measured envelope")
            reference = lo/2-nose-radius if inside else radius-hi/2
            baseline = reference-envelope/2
            row = dict(target=target, radius_mm=radius, envelope_mm=envelope,
                       reference_gap_mm=round(baseline, 9), lower_bound_mm=None, margin_mm=None, position_budget_mm=None)
            if not common_missing and diameter is not None and request.required_gap_mm is not None:
                row["position_budget_mm"] = _lower(reference-diameter/2-request.hub_offset_radial_mm
                                                   -request.required_gap_mm)
            if not common_missing and diameter is not None and bounds.position_radial_mm is not None:
                # Hole and hub errors are independent bounds relative to one datum.
                gap = reference-diameter/2-request.hub_offset_radial_mm-bounds.position_radial_mm
                row["lower_bound_mm"] = _lower(gap)
                if row["lower_bound_mm"] <= 0:
                    issues.append("possible_contact")
                if request.required_gap_mm is not None:
                    row["margin_mm"] = _lower(gap-request.required_gap_mm)
                    if row["margin_mm"] < 0:
                        issues.append("gap_below_requirement")
            rows.append(row)
    complete = all(s["lower_bound_mm"] is not None for s in rows)
    minimum = min(s["lower_bound_mm"] for s in rows) if complete else None
    return dict(status="hold", production_release=False, scope="radial_register_clearance_only",
                location="tip" if inside else "root", diameter_basis=basis, diameter_range_mm=[lo, hi],
                requested=request.model_dump(exclude_none=True), missing=missing, issues=sorted(set(issues)),
                sites=rows, minimum_gap_mm=minimum,
                limiting_sites=[s["target"] for s in rows if complete and s["lower_bound_mm"] == minimum])

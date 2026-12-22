"""Axial change review for a required full thread depth. No CAD changes."""
from decimal import ROUND_CEILING

from pydantic import Field

from .ir.common import Strict
from .slot_layout import Allowance, Length, _d


class BlindDepthLimits(Strict):
    basis: str = Field(pattern=r"\S", max_length=1024)
    stock_min_mm: Length = Field(description="从入口沿进给方向覆盖整个刀具包络的保证最小料厚")
    tip_max_mm: Length = Field(description="直段末端到钻尖的最大轴向长度")
    wall_min_mm: Length = Field(description="钻尖之后要求保留的最小轴向余壁")
    pilot_excess_mm: Allowance = Field(description="底孔直段深度可能增大的上限")
    step_mm: Length = Field(ge=1e-6, description="以零为起点的可编程深度步距")


def _blind_trial(site, pilot, target):
    current = _d(pilot["straight_depth_mm"])
    result = dict(action="review_blind_depth", current_mm=float(current),
                  nominal_shortfall_mm=float(max(0, target-current)))
    limits = site.blind_limits
    pending = [name for name in ("tap_process", "pilot_shortfall_mm", "thread_excess_mm", "blind_limits")
               if getattr(site, name) is None]
    result["pending"] = pending
    if site.tap_process is None or site.pilot_shortfall_mm is None or site.thread_excess_mm is None:
        return result
    required = target + _d(site.thread_excess_mm) + _d(site.pilot_shortfall_mm) + site.tap_process.required()
    result.update(required_straight_mm=float(required), process_shortfall_mm=float(max(0, required-current)))
    if limits is None:
        return result
    if limits.tip_max_mm < pilot["tip"]["length_mm"]:
        raise ValueError("tip_max_mm does not cover the measured drill point")
    maximum = (_d(limits.stock_min_mm) - _d(limits.wall_min_mm)
               - _d(limits.tip_max_mm) - _d(limits.pilot_excess_mm))
    result.update(limits=limits.model_dump(), max_straight_mm=float(maximum),
                  process=site.tap_process.model_dump(), pilot_shortfall_mm=site.pilot_shortfall_mm,
                  thread_excess_mm=site.thread_excess_mm)
    if current > maximum:
        return dict(result, action="review_existing_tip_wall", existing_overrun_mm=float(current-maximum))
    if required <= current:
        return dict(result, action="retain_depth_for_review", remaining_axial_mm=float(current-required))
    step = _d(limits.step_mm)
    trial = (required/step).to_integral_value(rounding=ROUND_CEILING)*step
    if trial > maximum:
        return dict(result, action="no_deeper_setting", extra_stock_for_next_step_mm=float(trial-maximum))
    return dict(result, action="trial_deeper_blind_pilot", trial_straight_mm=float(trial),
                increase_mm=float(trial-current), remaining_axial_mm=float(trial-required),
                tip_wall_mm=float(_d(limits.stock_min_mm)-trial-_d(limits.tip_max_mm)-_d(limits.pilot_excess_mm)))


def review_changes(group, by_id, sites, quantity_agrees, pilot_agrees):
    """Preserve the transcribed callout. Never count an open exit as drillable stock."""
    target = _d(group.depth_mm)
    rows = []
    for name in group.sites:
        item, site = by_id[name], sites[name]
        if "pilot" in item:
            row = _blind_trial(site, item["pilot"], target)
        elif "oblique_exit" in item or "plane_to_plane_bore" in item:
            if site.blind_limits is not None:
                raise ValueError("blind limits supplied for an open segment")
            if "oblique_exit" in item:
                bore = item["oblique_exit"]
                low, high = _d(bore["min_depth_mm"]), _d(bore["max_depth_mm"])
            else:
                low = high = _d(item["plane_to_plane_bore"]["straight_depth_mm"])
            row = dict(action="review_open_end", short_side_deficit_mm=float(max(0, target-low)),
                       long_side_deficit_mm=float(max(0, target-high)),
                       pending=["verify_depth_definition", "verify_local_stock_and_mating_clearance"])
        else:
            row = dict(action="resolve_geometry", pending=[item["status"]])
        if row["action"] in ("trial_deeper_blind_pilot", "retain_depth_for_review"):
            issues = []
            if not quantity_agrees:
                issues.append("unique_bore_count")
            if pilot_agrees is False:
                issues.append("drawn_pilot_depth")
            if issues:
                row = dict(action="resolve_group_before_trial", pending=issues)
            elif "trial_straight_mm" in row:
                row["review_pilot_callout"] = True
        rows.append(dict(site=name, **row))
    return dict(assumption="callout_is_required_full_thread_depth", sites=rows,
                review_required=True, production_release=False)

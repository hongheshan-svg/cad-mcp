"""Compare permitted straight bores and screw lengths without changing the counterbore seat."""
import hashlib
import json

from pydantic import Field

from .counterbore_joint import CounterboreJoint, _d, _screen, _trial
from .drawing_delivery import Label
from .ir.common import Strict
from .selection import SelectionOption, SelectionReview, compare_selection
from .selection_order import screening_only
from .slot_layout import Length


class ClearanceReview(Strict):
    basis: Label
    cost_basis: Label
    safety_checks: list[Label] = Field(min_length=1, max_length=60)
    options: list[SelectionOption] = Field(min_length=1, max_length=128)


class ClearanceSearch(Strict):
    basis: Label = Field(description="允许更改直通孔的依据。径向损失含孔位及孔径误差，勿重复扣减")
    extra_diameters_mm: list[Length] = Field(default_factory=list, max_length=32,
        description="仅列允许扩孔的成品直径。自动保留原孔，空表锁定原孔")
    bearing_diameter_min_mm: Length = Field(description="头下可用平支承面外径下限，扣除外缘倒角，另用于核对承压宽度")
    min_root_gap_mm: Length
    min_bearing_width_mm: Length
    review: ClearanceReview | None = None


def _with_bore(joint, diameter):
    sites = [site.model_copy(update={"clearance_diameter_mm": diameter}) for site in joint.sites]
    return joint.model_copy(update={"sites": sites})


@screening_only
def search_clearance(joint: CounterboreJoint, search: ClearanceSearch):
    """Keep the entire input stack fixed other than the selected bore and screw."""
    site = joint.sites[0]
    original = site.clearance_diameter_mm
    diameters = [original, *sorted(search.extra_diameters_mm)]
    if len(set(diameters)) != len(diameters) or any(
            not original < d < site.seat_diameter_mm for d in diameters[1:]):
        raise ValueError("extra diameters must be distinct enlargements inside the existing seat")
    if len(diameters)*len(joint.options) > 128:
        raise ValueError("at most 128 bore and screw combinations per review")
    if not joint.major_mm < search.bearing_diameter_min_mm <= joint.head_diameter_mm:
        raise ValueError("invalid effective bearing diameter")
    if any(o.root_mm is None for o in joint.options):
        raise ValueError("a bounded root diameter is required for every screw")
    # Bind assessments to these exact stacks, limits and candidate identities.
    payload = [joint.model_dump(mode="json"), search.model_dump(mode="json", exclude={"review"})]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    offset, gap, width = map(_d, (joint.radial_allowance_mm, search.min_root_gap_mm, search.min_bearing_width_mm))
    upper = _d(search.bearing_diameter_min_mm) - 2*(width + offset)
    candidates, rows = {}, []
    for diameter in diameters:
        revised = _with_bore(joint, diameter)
        for index, option in enumerate(joint.options):
            row = _screen(revised, option)
            root = _d(option.root_mm)
            lower = root + 2*(gap + offset)
            bore = _d(diameter)
            if bore < lower:
                row["failures"].append("root_gap")
            if bore > upper:
                row["failures"].append("bearing_width")
            # Spare radial displacement, accounting for the head-to-seat limit as well.
            spare = min(bore-lower, upper-bore,
                        _d(site.seat_diameter_mm)-_d(joint.head_diameter_mm)-2*offset)/2
            model = f"{option.code} / D{diameter:g} / {len(rows)+1}-{digest[:16]}"
            row.update(model=model, screw_index=index, diameter_mm=diameter,
                       min_bore_mm=float(lower), max_bore_mm=float(upper),
                       bearing_width_mm=float((_d(search.bearing_diameter_min_mm)-bore)/2-offset),
                       spare_radial_mm=float(spare))
            rows.append(row)
            if not row["failures"]:
                candidates[model] = row

    report = dict(status="conflict", basis=search.basis, input_sha256=digest, quantity=len(joint.sites),
                  original_diameter_mm=original, options=rows, selected=None, trial=None, geometry_only=True)
    if search.review:
        review = SelectionReview(**search.review.model_dump())
        if {o.model for o in review.options} != set(candidates):
            raise ValueError("review must cover exactly the current feasible bore and screw combinations")
        comparison = compare_selection(review)
        report["comparison"] = comparison
        if any(item["status"] == "pending" for item in comparison["assessments"]):
            comparison.update(status="pending_evidence", preferred=[])
        if comparison["status"] != "preferred_for_review":
            return dict(report, status="review_required")
        chosen = candidates[comparison["preferred"][0]]
        reason = "reviewed_priorities"
    elif candidates:
        # Geometry trial only. A unit screw price cannot stand in for a complete installed cost.
        chosen = min(candidates.values(), key=lambda r: (-r["spare_radial_mm"], r["diameter_mm"],
                     -min(r["overlap_min_mm"] - joint.min_overlap_mm,
                          r["thread_reserve_mm"] - joint.min_tip_reserve_mm), r["code"]))
        reason = "radial_trial_only"
    else:
        return report
    revised = _with_bore(joint, chosen["diameter_mm"])
    trial = _trial(revised, joint.options[chosen["screw_index"]])
    trial.update(diameter_mm=chosen["diameter_mm"], sites=[s.model_dump(mode="json") for s in revised.sites])
    return dict(report, status="review", reason=reason, selected=rows.index(chosen), trial=trial)

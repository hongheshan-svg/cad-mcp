"""Compare two measured rotating groups at the same fixed installation positions."""
import math

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .rotary_drive import RotaryDrive, plan_rotary_drive


class RotaryComparison(Strict):
    baseline: RotaryDrive
    candidate: RotaryDrive
    basis: Source
    renamed_instances: dict[str, Source] = Field(default_factory=dict, max_length=2000,
                                                 description="基线实例名到候选实例名，未改名的自动按原名匹配")
    minimum_reduction_fraction: float | None = Field(
        default=None, strict=True, ge=1e-12, lt=1, description="有明确减惯量目标时填写。省略时仅比较改版影响")

    @model_validator(mode="after")
    def matched(self):
        a, b = self.baseline, self.candidate
        if a.origin_mm != b.origin_mm or a.axis != b.axis:
            raise ValueError("use identical output axis and origin")
        if a.states or b.states:
            raise ValueError("inertia comparison requires empty states")
        if self.renamed_instances.keys() - set(a.moving_instances):
            raise ValueError("unknown baseline instance")
        right = {p.instance: p for p in b.parts}
        frames = {}
        for p in a.parts + b.parts:
            key = p.referenced_sha256, p.configuration
            if frames.setdefault(key, p.frame) != p.frame:
                raise ValueError("inconsistent readings across assemblies")
        for p in a.parts:
            q = right.pop(self.renamed_instances.get(p.instance, p.instance), None)
            if q is None:
                raise ValueError("missing or reused candidate instance")
            if p.assembly_from_part_mm != q.assembly_from_part_mm:
                raise ValueError("installation pose changed")
        if right:
            raise ValueError("unpaired candidate instances")
        return self


def compare_rotary_groups(request: RotaryComparison) -> dict:
    before, after = (plan_rotary_drive(d) for d in (request.baseline, request.candidate))
    right = {r["instance"]: r for r in after["parts"]}
    shared, old, new, pairs = [], [], [], []
    for a in before["parts"]:
        b = right[request.renamed_instances.get(a["instance"], a["instance"])]
        same = (a["sha256"], a["configuration"]) == (b["sha256"], b["configuration"])
        if same:
            shared.append(a["inertia_kg_m2"])
        else:
            old.append(a["inertia_kg_m2"])
            new.append(b["inertia_kg_m2"])
        pairs.append(dict(baseline=a["instance"], candidate=b["instance"], shared=same,
                          mass_change_kg=b["mass_kg"]-a["mass_kg"]))
    # Common inertia cancels in the numerator. Its upper bound is adverse for a positive target.
    common = [math.fsum(j[i] for j in shared) for i in (0, 1)]
    low = math.fsum(j[0] for j in old)
    high = math.fsum(j[1] for j in new)
    target = request.minimum_reduction_fraction
    delta = low-high
    change = [math.fsum(j[0] for j in new) - math.fsum(j[1] for j in old), -delta]
    margin = delta-target*(low+common[1]) if target is not None else None
    denominator = low + common[1 if delta >= 0 else 0]
    fraction = delta/denominator if low+common[0] > 0 else None
    met = margin is not None and fraction is not None and margin >= 0
    status = "comparison_only" if target is None else ("trial_only" if met else "target_unproven")
    return dict(status=status, production_release=False,
                baseline_mass_kg=before["mass_kg"], candidate_mass_kg=after["mass_kg"],
                mass_change_kg=math.fsum(p["mass_change_kg"] for p in pairs),
                inertia_change_kg_m2=change, baseline_center_mm=before["center_mm"],
                candidate_center_mm=after["center_mm"],
                basis=request.basis, baseline_scope=request.baseline.basis, candidate_scope=request.candidate.basis,
                baseline_inertia_kg_m2=before["inertia_kg_m2"], candidate_inertia_kg_m2=after["inertia_kg_m2"],
                shared_inertia_kg_m2=common, reduction_lower_fraction=fraction, target_fraction=target,
                additional_common_budget_kg_m2=margin/target if target is not None and fraction is not None else None,
                pairs=pairs)

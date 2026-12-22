"""Link a fork drive to a registered assembly without changing the working targets."""
import math

from pydantic import Field, model_validator

from .assembly_step import AssemblyStep
from .carriage_revision import CarriageRevision
from .drawing_delivery import Label
from .guide_patterns import GuidePatterns
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class SecondarySweep(Strict):
    basis: Label
    limits_mm: dict[Label, tuple[Position, Position]] = Field(min_length=1, max_length=8,
        description="各平行分轴相对注册位的全范围，含越程和回差")
    clearance_mm: Length
    uncertainty_mm: Allowance
    budget: int = Field(default=512, strict=True, ge=1, le=2048)


class RailRecovery(Strict):
    basis: Label
    increment_mm: Length = Field(ge=.001, description="保留实测孔列，沿端面试加长的步距")
    max_extension_mm: Length
    export_step: bool = False


class InstalledStop(Strict):
    scene: AssemblyStep = Field(description="止挡原位的装配复核，输出坐标系必须为基板系，含 sweep")
    backing: Label
    fork: Label
    bolt: Label
    nut: Label
    bracket: Label
    guide_patterns: GuidePatterns | None = None
    rail_recovery: RailRecovery | None = None
    secondary_sweep: SecondarySweep | None = None
    load_revision: CarriageRevision | None = None
    export_step: bool = False

    @model_validator(mode="after")
    def roles(self):
        sw = self.scene.sweep
        if not sw or len(sw.moving)+len(sw.fixed) > 64:
            raise ValueError("require an installed sweep of up to 64 occurrences")
        if (len({self.backing, self.fork, self.bolt, self.nut, self.bracket}) != 5
                or not {self.backing, self.fork}.issubset(sw.moving)
                or not {self.bolt, self.nut, self.bracket}.issubset(sw.fixed)):
            raise ValueError("require distinct moving plate and fork and fixed bolt, nut and bracket")
        if self.rail_recovery and not self.guide_patterns:
            raise ValueError("rail recovery requires a measured guide pattern and support")
        if self.secondary_sweep:
            duty = self.guide_patterns.duty if self.guide_patterns else None
            if not duty or duty.secondary_axes.keys() != self.secondary_sweep.limits_mm.keys():
                raise ValueError("provide sweep limits for every secondary axis")
            first = next(iter(duty.secondary_axes.values())).axis
            for key, group in duty.secondary_axes.items():
                if min(math.dist(first, [s*x for x in group.axis]) for s in (-1, 1)) > 1e-10:
                    raise ValueError("independent secondary sweeps require parallel axes")
                lo, hi = self.secondary_sweep.limits_mm[key]
                if not lo <= 0 <= hi or lo >= hi or any(not lo <= v.offset_mm <= hi for v in group.states.values()):
                    raise ValueError("secondary sweep must include datum and every load pose")
                if not set(group.members).intersection(sw.moving):
                    raise ValueError("secondary sweep requires registered geometry for each head")
        if self.guide_patterns and self.guide_patterns.support not in set(sw.fixed)-{self.bolt, self.nut, self.bracket}:
            raise ValueError("require a separate fixed rail support in the assembly")
        if self.guide_patterns and self.guide_patterns.duty:
            duty = self.guide_patterns.duty
            if any({self.backing, self.fork}.intersection(a.members) for a in duty.secondary_axes.values()):
                raise ValueError("drive plate and fork cannot travel on a secondary axis")
            fixed = {k.casefold() for k in sw.fixed}
            if (set(duty.members) != set(sw.moving) or any(m.instance.casefold() in fixed for m in duty.accessories)
                    or any(k.casefold() in fixed for c in duty.cases.values() for k in c.payload)):
                raise ValueError("mass list must cover exactly the moving instances and exclude fixed parts")
        if self.load_revision:
            self.load_revision.bind(self)
        return self

    def expanded(self, request):
        g = request.guide
        sw = self.scene.sweep
        if not g or not g.stop_mount or g.stop_mount.advance_mm != 0:
            raise ValueError("start from an installed unadjusted stop")
        if g.twin_refit or g.shoulder_trial:
            raise ValueError("check guide and plate revisions in separate studies")
        if sw.travel_mm != request.travel_mm:
            raise ValueError("drive and assembly work targets differ")
        if sw.uncertainty_mm < g.stop_error_mm or sw.clearance_mm < g.operating_clearance_mm:
            raise ValueError("sweep must include stop error and operating clearance")
        # Keep the actual contact uncertainty for the far end. At the near end
        # the installed sweep may require a stricter gap than the drive alone.
        gap = sw.clearance_mm+(sw.uncertainty_mm-g.stop_error_mm)
        bounds = (sw.travel_mm[0]-sw.overrun_mm[0], sw.travel_mm[1]+sw.overrun_mm[1])
        return type(request).model_validate(dict(request.model_dump(), travel_mm=bounds,
            guide=dict(g.model_dump(), operating_clearance_mm=gap)))

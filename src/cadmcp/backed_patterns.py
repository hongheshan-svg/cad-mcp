"""Search rectangular pitch pairs for new trial parts, retaining the fixed load frame."""
import itertools
from typing import Literal

from pydantic import Field, model_validator

from .backed_loads import BackedLoads
from .ir.common import Strict
from .joint_preload import Source
from .slot_layout import Allowance, Length


class TrialFoot(Strict):
    project: Source
    part_no: Source
    title: Source
    material: Source
    corner_radius_mm: Allowance = Field(description="试件等圆角半径，须经重建实体与来源双向比对")
    surface_treatment: Source
    sheet: Literal["auto", "A4", "A3", "A2", "A1", "A0"] = "auto"


class BackedPatterns(Strict):
    template: BackedLoads
    interface: Literal["fixed", "new_pair"] = Field(default="fixed", description="既有机脚锁定。仅新制配对试件允许改孔")
    basis: Source = Field(description="接口约束、最小余壁及备选孔距的依据")
    web_min_mm: Length
    x_pitches_mm: list[Length] = Field(default_factory=list, max_length=8)
    y_pitches_mm: list[Length] = Field(default_factory=list, max_length=8)
    foot: TrialFoot | None = Field(None, description="按选中试件重建矩形夹持件。可有等圆角和普通通孔")

    @model_validator(mode="after")
    def scope(self):
        q = self.template
        points = q.joint.axes_mm
        xs, ys = (sorted({p[i] for p in points}) for i in (0, 1))
        if len(points) != 4 or len(xs) != 2 or len(ys) != 2:
            raise ValueError("expected the four corners of an axis-aligned rectangle")
        if q.process is None:
            raise ValueError("preload process and pressure limits required")
        if self.interface == "fixed" and (self.x_pitches_mm or self.y_pitches_mm):
            raise ValueError("fixed equipment cannot be re-drilled")
        if self.interface == "new_pair" and q.parts:
            raise ValueError("a changed foot requires new mass readings, use explicit trial point loads")
        if self.foot and self.foot.part_no.casefold() == q.joint.internal.part_no.casefold():
            raise ValueError("use a distinct trial part number for the clamped member")
        if len(self.patterns()) > 12 or len(self.patterns())*len(q.states) > 192:
            raise ValueError("split the search into fewer pitch pairs or states")
        return self

    def patterns(self):
        points = self.template.joint.axes_mm
        xs, ys = (sorted({p[i] for p in points}) for i in (0, 1))
        dx, dy = xs[1]-xs[0], ys[1]-ys[0]
        rows = [((dx, dy), points)]
        for w, h in itertools.product(sorted(set(self.x_pitches_mm or [dx])),
                                      sorted(set(self.y_pitches_mm or [dy]))):
            if (w, h) == (dx, dy):
                continue
            axes = [((sum(xs)+(w if x == xs[1] else -w))/2,
                     (sum(ys)+(h if y == ys[1] else -h))/2) for x, y in points]
            rows.append(((w, h), axes))
        return rows

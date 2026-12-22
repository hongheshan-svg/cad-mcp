"""Choose a plain through-bored spacer for a rigid stack. All lengths in mm."""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_scope import spec_digest
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .rules import check_part

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Positive = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Nonnegative = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class SpacerOption(Strict):
    """Finished sizes with symmetric deviations. Costs share one currency and basis."""
    code: Text
    source: Text
    outer_mm: Positive
    bore_mm: Positive
    outer_pm_mm: Positive
    bore_pm_mm: Positive
    length_pm_mm: Positive
    max_length_mm: Positive
    edge_loss_mm: Nonnegative = Field(description="每条端棱的径向及轴向最大退让量，含倒钝或倒角")
    unit_cost: Nonnegative
    manufacturing_rank: Annotated[int, Field(strict=True, ge=0)]
    installation_rank: Annotated[int, Field(strict=True, ge=0)]


class SpacerRequest(Strict):
    """Coaxial circular envelopes. Use limiting dimensions common to both seats."""
    project: Text
    revision: Text
    model: Text
    part_no: Text
    title: Text
    quantity: Annotated[int, Field(strict=True, gt=0)]
    material: Text
    density_kg_m3: Positive
    surface_treatment: Text
    basis: Text
    target_mm: Positive
    target_pm_mm: Positive
    stack_mm: Nonnegative = Field(description="除本隔套外的串联总厚度")
    stack_pm_mm: Nonnegative = Field(description="其余叠层最坏累计对称偏差")
    shaft_max_mm: Positive
    offset_max_mm: Nonnegative = Field(description="相对轴、支承及包络中心的最大径向偏移")
    min_clearance_mm: Nonnegative = Field(description="最小单边径向间隙")
    envelope_diameter_mm: Positive
    seat_opening_max_mm: Nonnegative
    seat_outer_min_mm: Positive
    min_support_mm2: Positive = Field(description="每端要求保证的平面圆环面积")
    min_wall_mm: Positive
    options: list[SpacerOption] = Field(min_length=1)

    @model_validator(mode="after")
    def bounds(self):
        if len({o.code.casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate option code")
        if self.target_mm <= self.stack_mm or self.stack_mm < self.stack_pm_mm:
            raise ValueError("invalid stack or nonpositive nominal length")
        if self.seat_outer_min_mm <= self.seat_opening_max_mm:
            raise ValueError("no supporting annulus")
        return self


def _mm(x: float) -> Decimal:
    return Decimal(str(x))


def assess_spacer_option(r: SpacerRequest, o: SpacerOption) -> dict:
    # Work in decimal mm at interval boundaries (e.g. 0.1 + 0.2).
    length = _mm(r.target_mm) - _mm(r.stack_mm)
    edge, offset = _mm(o.edge_loss_mm), _mm(r.offset_max_mm)
    dt, db, dl = _mm(o.outer_pm_mm), _mm(o.bore_pm_mm), _mm(o.length_pm_mm)
    outer, bore = _mm(o.outer_mm), _mm(o.bore_mm)
    wall = (outer - dt - bore - db) / 2
    clearance = (bore - db - _mm(r.shaft_max_mm)) / 2 - offset
    # Intersect the spacer flat with a guaranteed concentric subset of each seat.
    ro = min((outer - dt) / 2 - edge, _mm(r.seat_outer_min_mm) / 2 - offset)
    ri = max((bore + db) / 2 + edge, _mm(r.seat_opening_max_mm) / 2 + offset)
    area = math.pi * float(max(ro - ri, 0) * (ro + ri))
    accumulated = _mm(r.stack_pm_mm) + dl
    checks = {
        "positive_bore": bore > db,
        "height": accumulated <= _mm(r.target_pm_mm),
        "length_limit": length + dl <= _mm(o.max_length_mm),
        "straight_length": length - dl > 2 * edge,
        "wall": wall >= _mm(r.min_wall_mm),
        "flat_end": wall > 2 * edge,
        "clearance": clearance >= _mm(r.min_clearance_mm),
        "envelope": outer + dt + 2 * offset <= _mm(r.envelope_diameter_mm),
        "support": area >= r.min_support_mm2,
    }
    bounds = dict(clearance_mm=float(clearance), wall_mm=float(wall), support_mm2=area,
                  straight_mm=float(length - dl - 2 * edge), flat_width_mm=float(wall - 2 * edge),
                  height_pm_mm=float(accumulated), total_cost=float(_mm(o.unit_cost) * r.quantity))
    if not all(math.isfinite(x) for x in bounds.values()):
        raise ValueError("nonfinite spacer result")
    return dict(code=o.code, rejected=[k for k, passed in checks.items() if not passed], **bounds)


def _trial(r: SpacerRequest, o: SpacerOption, length: float):
    part = PartSpec(name=r.model, part_no=r.part_no, title=r.title, material=r.material,
                    material_density_kg_m3=r.density_kg_m3, surface_treatment=r.surface_treatment,
                    parameters={"H": length, "D": o.outer_mm, "B": o.bore_mm},
                    base=dict(type="shaft", steps=[dict(length="H", diameter="D")],
                              bores=[dict(diameter="B")]))
    # A3 section view, keeping space for dimensions, notes and title block.
    scale = next((s for s in (5, 2) if length * s <= 230 and o.outer_mm * s <= 110), "auto")
    sheet = DrawingSpec(model=r.model, sheet="A3", orientation="landscape", scale=scale,
                        title_block=dict(Project=r.project, Quantity=str(r.quantity), revision=r.revision),
                        notes=["方案试算，禁止投产。",
                               f"试算偏差（mm）：长±{o.length_pm_mm}，外径±{o.outer_pm_mm}，孔径±{o.bore_pm_mm}。",
                               f"端棱径向、轴向退让各不超过{o.edge_loss_mm} mm。"]).for_ai()
    resolved = resolve_part(part)
    findings = check_part(resolved)
    findings.extend(check_drawing(plan_part_drawing(sheet, resolved, frame_left_mm=25)))
    if errors := [item for item in findings if item["severity"] == "error"]:
        raise ValueError(f"spacer trial checks failed {errors}")
    return dict(part=part.model_dump(mode="json"), drawing=sheet.model_dump(mode="json")), findings


def plan_spacer(request: SpacerRequest | dict) -> dict:
    """Only generate a trial for the best geometrically feasible candidate."""
    r = SpacerRequest.model_validate(request)
    length = _mm(r.target_mm) - _mm(r.stack_mm)
    reports = [assess_spacer_option(r, o) for o in r.options]
    feasible = [o for o, result in zip(r.options, reports) if not result["rejected"]]
    out = dict(status="hold", production_release=False, length_mm=float(length),
               request_sha256=spec_digest(r.model_dump(mode="json")), options=reports,
               selected=None, jobs=[], review=["载荷与变形", "材料与工艺", "端面平行度和同轴度", "实际配合及装拆"])
    if feasible:
        best = min(feasible, key=lambda o: (o.unit_cost, o.manufacturing_rank, o.installation_rank, o.code))
        job, findings = _trial(r, best, float(length))
        out.update(selected=best.code, jobs=[job], job_sha256=spec_digest(job), findings=findings)
    return out

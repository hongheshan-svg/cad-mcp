"""Size and compile a four-post support with a clear through passage along Y."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
import math
from typing import Annotated

from pydantic import Field, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_scope import spec_digest
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .project_brief import AssemblyTemplate, ProjectBrief, compile_brief
from .spacer import Nonnegative, Positive, SpacerOption, SpacerRequest, Text, assess_spacer_option, plan_spacer
from .support_measurement import check_support_measurements

Name = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,39}$")]


class SupportPlate(Strict):
    thickness_mm: Positive
    thickness_pm_mm: Positive
    hole_mm: Positive
    hole_pm_mm: Positive
    position_radius_mm: Nonnegative = Field(description="各孔轴线相对共同装配基准的径向偏差上限，含装配偏移")
    edge_loss_mm: Nonnegative = Field(description="各孔口及外边每侧最大退让量")

    @model_validator(mode="after")
    def positive_sizes(self):
        if self.hole_mm <= self.hole_pm_mm or self.thickness_mm <= self.thickness_pm_mm + 2 * self.edge_loss_mm:
            raise ValueError("plate requires a positive through bore and a straight wall")
        return self


class SupportRequest(Strict):
    """Matched parallel plates, one material. Each post has one full-height spacer."""
    project: Name
    number_prefix: Text
    revision: Text
    basis: Text
    material: Text
    density_kg_m3: Positive
    surface_treatment: Text
    bottom: SupportPlate
    top: SupportPlate
    target_mm: Positive
    target_pm_mm: Positive
    passage_width_mm: Positive
    passage_height_mm: Positive
    max_width_mm: Positive
    max_depth_mm: Positive
    min_pitch_y_mm: Positive
    fixed_pitch_mm: tuple[Positive, Positive] | None = None
    grid_mm: Positive = Field(description="自由孔距和外形向上取整的步长")
    outline_pm_mm: Positive = Field(description="以中心对称的整板宽、深尺寸单侧偏差")
    local_height_pm_mm: Nonnegative = Field(description="各站高度附加单侧偏差，含两板局部形位及通道内凸出量")
    max_spread_mm: Positive = Field(description="允许的最大站间高度差")
    max_diagonal_mm: Positive = Field(description="允许的四支点两对角高度和之差的绝对值")
    shaft_max_mm: Positive = Field(description="穿过三段孔的同一圆柱包络直径上限，轴线位于理论位置")
    post_offset_mm: Nonnegative = Field(description="隔套轴线相对理论孔位的径向偏差上限")
    min_clearance_mm: Nonnegative
    min_wall_mm: Positive
    min_support_mm2: Positive
    min_post_gap_mm: Positive
    min_edge_mm: Positive = Field(description="隔套外缘或孔口至板边有效平面的最小余量")
    tool_radius_mm: Positive = Field(description="理论孔轴处装拆所需径向包络，含余量")
    pair_cost_per_mm2: Positive = Field(description="两块指定厚度板合计的单位投影面积比较成本，与隔套同币种")
    options: list[SpacerOption] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_request(self):
        if self.target_mm <= self.bottom.thickness_mm + self.top.thickness_mm:
            raise ValueError("nominal height must exceed both plates together")
        if len({o.code.casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate option code")
        return self


def _d(x):
    return Decimal(str(x))


def _ceil(value, step):
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def _size(r, o):
    plates = [r.bottom, r.top]
    thickness = sum(_d(p.thickness_mm) for p in plates)
    plate_pm = sum(_d(p.thickness_pm_mm) for p in plates)
    local = _d(r.local_height_pm_mm)
    length = _d(r.target_mm) - thickness
    dz = _d(o.length_pm_mm) + local
    shift = _d(r.post_offset_mm)
    # All radii below are measured about the same nominal assembly axis.
    post = (_d(o.outer_mm) + _d(o.outer_pm_mm)) / 2 + shift
    opening = max((_d(p.hole_mm) + _d(p.hole_pm_mm)) / 2 + _d(p.edge_loss_mm)
                  + _d(p.position_radius_mm) for p in plates)
    through = [(_d(p.hole_mm) - _d(p.hole_pm_mm) - _d(r.shaft_max_mm)) / 2
               - _d(p.position_radius_mm) for p in plates]
    tool = _d(r.tool_radius_mm)
    border = max(post, opening, tool) + _d(r.min_edge_mm) + max(_d(p.edge_loss_mm) for p in plates)
    step = _d(r.grid_mm)
    min_pitch = max(2 * post + _d(r.min_post_gap_mm), 2 * opening + _d(r.min_wall_mm), 2 * tool)
    if r.fixed_pitch_mm:
        px, py = map(_d, r.fixed_pitch_mm)
    else:
        px = _ceil(max(min_pitch, 2 * post + _d(r.passage_width_mm)), step)
        py = _ceil(max(min_pitch, _d(r.min_pitch_y_mm) + 2 * shift), step)
    tolerance = _d(r.outline_pm_mm)
    w, depth = [_ceil(p + 2 * border + tolerance, step) for p in (px, py)]
    pitch = min(px, py)
    # A guaranteed seat stops at the nearest plate edge or neighbouring hole.
    seat = min((w - tolerance - px) / 2, (depth - tolerance - py) / 2)
    seat -= max(_d(p.edge_loss_mm) for p in plates)
    seat = min(seat, pitch - opening)
    checks = {
        "bottom_clearance": through[0] >= _d(r.min_clearance_mm),
        "top_clearance": through[1] >= _d(r.min_clearance_mm),
        "plate_web": pitch - 2 * opening >= _d(r.min_wall_mm),
        "tool_access": pitch >= 2 * tool,
        "post_gap": pitch - 2 * post >= _d(r.min_post_gap_mm),
        "pitch_y": py - 2 * shift >= _d(r.min_pitch_y_mm),
        "passage_width": px - 2 * post >= _d(r.passage_width_mm),
        "passage_height": length - dz >= _d(r.passage_height_mm),
        "spread": 2 * dz <= _d(r.max_spread_mm),
        "diagonal": 4 * dz <= _d(r.max_diagonal_mm),
        "width": w + tolerance <= _d(r.max_width_mm),
        "depth": depth + tolerance <= _d(r.max_depth_mm),
        "seat": seat > opening,
    }
    cost = w * depth * _d(r.pair_cost_per_mm2) + 4 * _d(o.unit_cost)
    bounds = dict(width_mm=w, depth_mm=depth, pitch_x_mm=px, pitch_y_mm=py, length_mm=length,
                  passage_width_min_mm=px - 2 * post, passage_height_min_mm=length - dz,
                  post_gap_min_mm=pitch - 2 * post, opening_radius_max_mm=opening,
                  bottom_clearance_mm=through[0], top_clearance_mm=through[1], spread_mm=2 * dz,
                  diagonal_mm=4 * dz, total_cost=cost)
    if not all(math.isfinite(float(v)) for v in bounds.values()):
        raise ValueError("nonfinite support result")
    row = dict(code=o.code, rejected=[k for k, ok in checks.items() if not ok],
               **{k: float(v) for k, v in bounds.items()})
    spacer = None
    if seat > opening:
        spacer = SpacerRequest(
            project=r.project, revision=r.revision, model=r.project + "Post", title="支承隔套",
            part_no=r.number_prefix + "-03", quantity=4, material=r.material, density_kg_m3=r.density_kg_m3,
            surface_treatment=r.surface_treatment, basis=r.basis, target_mm=r.target_mm,
            target_pm_mm=r.target_pm_mm, stack_mm=float(thickness), stack_pm_mm=float(plate_pm + local),
            shaft_max_mm=r.shaft_max_mm, offset_max_mm=r.post_offset_mm, min_clearance_mm=r.min_clearance_mm,
            envelope_diameter_mm=float(pitch), seat_opening_max_mm=float(2 * opening),
            seat_outer_min_mm=float(2 * seat), min_support_mm2=r.min_support_mm2,
            min_wall_mm=r.min_wall_mm, options=[o])
        result = assess_spacer_option(spacer, o)
        row["spacer"] = result
        row["rejected"].extend("spacer." + k for k in result["rejected"])
    return row, spacer, cost

def _compile(r, row, spacer):
    post = plan_spacer(spacer)["jobs"][0]
    templates = [(PartSpec.model_validate(post["part"]), DrawingSpec.model_validate(post["drawing"]))]
    pitch = dict(PX=row["pitch_x_mm"], PY=row["pitch_y_mm"])
    planar = dict(W=row["width_mm"], D=row["depth_mm"], **pitch)
    data = dict(**planar, BaseT=r.bottom.thickness_mm, TopT=r.top.thickness_mm,
                Height=r.target_mm, BottomHole=r.bottom.hole_mm, TopHole=r.top.hole_mm)
    demands = {spacer.model: dict(function="保持上下板间距", part_no=spacer.part_no, basis=r.basis,
                                  drivers_mm={"H": dict(Height=1, BaseT=-1, TopT=-1)},
                                  checks=["四个支点等高及对角差", "夹紧变形和端面平行度"])}
    quantities = {spacer.model: 4}
    positions = [(x + "PX/2", y + "PY/2") for y in ("-", "") for x in ("-", "")]
    for suffix, title, number, thickness, plate in [
            ("Bottom", "支架底板", "-01", "BaseT", r.bottom),
            ("Top", "支架顶板", "-02", "TopT", r.top)]:
        name = r.project + suffix
        no = r.number_prefix + number
        part = PartSpec(name=name, title=title, part_no=no, material=r.material,
                        material_density_kg_m3=r.density_kg_m3, surface_treatment=r.surface_treatment,
                        parameters=dict(**planar, T=plate.thickness_mm, Bore=plate.hole_mm),
                        base=dict(type="extrude", thickness="T", profile=dict(shape="rect", width="W", height="D")),
                        features=[dict(feature="hole", type="simple", name="PostHole", size="Bore",
                                       positions=positions)])
        drawing = DrawingSpec(
            model=name, sheet="A3", orientation="landscape",
            title_block=dict(Project=r.project, Quantity="1", revision=r.revision),
            notes=["方案试算，禁止投产。",
                   f"试算偏差（mm）：板厚±{plate.thickness_pm_mm}，孔径±{plate.hole_pm_mm}。",
                   f"板宽和深度各±{r.outline_pm_mm} mm，棱边退让不超过{plate.edge_loss_mm} mm。",
                   f"孔轴相对装配理论位置的径向偏差不超过{plate.position_radius_mm} mm。"]).for_ai()
        templates.append((part, drawing))
        quantities[name] = 1
        drivers = {k: {k: 1} for k in planar}
        drivers.update(T={thickness: 1}, Bore={suffix + "Hole": 1})
        demands[name] = dict(function=title, part_no=no, basis=r.basis, drivers_mm=drivers,
                             checks=["端面平面度", "孔距和装配基准"])
    assembly_no = r.number_prefix + "-00"
    components = [dict(id="Bottom", source="part:" + r.project + "Bottom"),
                  dict(id="Top", source="part:" + r.project + "Top",
                       place=dict(offset=[0, 0, "TopZ"], mode="fixed"))]
    for i, (x, y) in enumerate(positions, 1):
        components.append(dict(id=f"Post{i}", source="part:" + spacer.model,
                               place=dict(offset=[x, y, "BaseT"], mode="fixed")))
    assembly = AssemblyTemplate(
        assembly=dict(name=r.project, part_no=assembly_no, title="四柱支架试装", components=components,
                      parameters=dict(**pitch, BaseT=data["BaseT"], TopZ=data["Height"] - data["TopT"])),
        drawing=DrawingSpec(model=r.project, orientation="landscape", sections="none", balloon_view="left",
                            scale=1 if max(planar["W"], planar["D"], r.target_mm) <= 150 else "auto",
                            title_block=dict(Project=r.project, revision=r.revision),
                            notes=["方案试算，禁止投产，未配置紧固件。",
                                   f"沿深度方向通道净宽不小于{r.passage_width_mm} mm，净高不小于{r.passage_height_mm} mm。",
                                   "复核四支点等高、端面贴合与装拆空间。"]).for_ai())
    brief = ProjectBrief(
        project=r.project, revision=r.revision, parts=demands,
        inputs={key: dict(value_mm=x, source=r.basis) for key, x in data.items()},
        assembly=dict(model=r.project, part_no=assembly_no, function="保持沿深度方向的贯通空间",
                      quantities=quantities, basis=r.basis, checks=["通道净空", "间隙与支承", "载荷和紧固"],
                      drivers_mm=dict(PX=dict(PX=1), PY=dict(PY=1), BaseT=dict(BaseT=1), TopZ=dict(Height=1, TopT=-1))))
    result = compile_brief(brief, templates, assembly)
    for job in result["jobs"]:
        part = resolve_part(PartSpec.model_validate(job["part"]))
        drawing = DrawingSpec.model_validate(job["drawing"])
        findings = check_drawing(plan_part_drawing(drawing, part, frame_left_mm=25))
        if errors := [f for f in findings if f["severity"] == "error"]:
            raise ValueError(f"support drawing failed {errors}")
        result["trace"][drawing.model]["findings"].extend(findings)
    return result


def plan_support(request: SupportRequest | dict) -> dict:
    """Compare complete assemblies. Emit no partial jobs if all candidates fail."""
    raw = request.model_dump() if isinstance(request, SupportRequest) else request
    r = SupportRequest.model_validate(raw)
    options, feasible = [], []
    for option in r.options:
        row, spacer, cost = _size(r, option)
        options.append(row)
        if not row["rejected"]:
            key = (cost, option.manufacturing_rank, option.installation_rank, option.code)
            feasible.append((key, row, spacer))
    out = dict(status="hold", production_release=False, selected=None, options=options, jobs=[],
               request_sha256=spec_digest(r.model_dump(mode="json")),
               review=["载荷、变形与稳定性", "四支点贴合、实测形位与垫调", "紧固防松、材料及装拆工具", "通道实际扫掠"])
    if feasible:
        _, best, spacer = min(feasible, key=lambda x: x[0])
        plan = _compile(r, best, spacer)
        out.update(plan, selected=best["code"])
        out["plan_sha256"] = spec_digest({key: plan[key] for key in ("jobs", "assembly", "assembly_drawing")})
    return out


def check_support(request: SupportRequest, request_sha256: str, plan_sha256: str,
                  bottom: dict, top: dict, spacer: dict, occurrences: list[dict]) -> dict:
    """Recompute expected sites from the frozen request, independently of measured axes."""
    request = SupportRequest.model_validate(request.model_dump())
    plan = plan_support(request)
    reason = None
    if not plan["selected"]:
        reason = "no feasible support"
    elif request_sha256 != plan["request_sha256"]:
        reason = "support requirements changed"
    elif plan_sha256 != plan["plan_sha256"]:
        reason = "support plan changed"
    if reason:
        return dict(passed=False, production_release=False, issues=[reason], sites=[])
    layout = next(row for row in plan["options"] if row["code"] == plan["selected"])
    option = next(o for o in request.options if o.code == plan["selected"])
    return check_support_measurements(
        width_mm=layout["width_mm"], depth_mm=layout["depth_mm"],
        pitch_x_mm=layout["pitch_x_mm"], pitch_y_mm=layout["pitch_y_mm"],
        height_mm=request.target_mm, bottom_mm=request.bottom.thickness_mm, top_mm=request.top.thickness_mm,
        bottom_hole_mm=request.bottom.hole_mm, top_hole_mm=request.top.hole_mm,
        outer_mm=option.outer_mm, bore_mm=option.bore_mm,
        bottom=bottom, top=top, spacer=spacer, occurrences=occurrences)

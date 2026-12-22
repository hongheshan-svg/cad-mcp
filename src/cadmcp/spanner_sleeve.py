"""Plan a plain, through-bored sleeve with two parallel wrench flats between shoulders."""
from decimal import Decimal, ROUND_CEILING

from pydantic import Field

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .ring_plate import RingFile, _Loss, _Offer, _Size
from .rules import check_part, summarize
from .selection_order import Priorities, shortlist


class JawOption(_Offer):
    across_mm: _Size
    opening_min_mm: _Size
    opening_max_mm: _Size
    head_max_mm: _Size
    contact_width_min_mm: _Size = Field(description="工艺要求的最小连续弦宽")


class SleeveDensity(Strict):
    kg_m3: float = Field(strict=True, gt=0, allow_inf_nan=False)
    basis: Label = Field(description="当前项目指定建模密度的独立依据。不得由回读质量倒推并自动采纳")


class SpannerSleeve(Strict):
    project: Label
    revision: Label
    part_no: Label
    material: Label
    density: SleeveDensity | None = Field(None, description="仅在项目明确给定时使用，省略保留原生材料映射")
    surface_treatment: Label | None = None
    basis: Label
    cost_basis: Label
    length_mm: _Size
    stock_mm: _Size
    bore_mm: _Size
    window_mm: tuple[_Size, _Size] = Field(description="从轴起端量取，已扣除两端禁切段和邻件占用的可用区间")
    step_mm: _Size = Field(description="扁位长度向上取整的工艺步长")
    diameter_error_mm: _Loss = Field(description="外径、通孔、对边尺寸共用的双向最大偏差")
    eccentricity_mm: _Loss = Field(description="扁位中心和孔中心各自相对外圆轴线的最大偏移")
    edge_error_mm: _Loss = Field(description="扁位每个端点的轴向总误差，含位置、长度和边缘损失")
    clearance_mm: _Size = Field(description="工具两侧各需保留的轴向间隙")
    slack_max_mm: _Size = Field(description="工具开口与对边的最大允许差值")
    wall_min_mm: _Size
    options: dict[Label, JawOption] = Field(min_length=1, max_length=32)
    built: RingFile | None = None


def _d(x):
    return Decimal(str(x))


def _screen(q, tool):
    lo, hi = map(_d, q.window_mm)
    err, ecc, edge = map(_d, (q.diameter_error_mm, q.eccentricity_mm, q.edge_error_mm))
    across, d, bore = map(_d, (tool.across_mm, q.stock_mm, q.bore_mm))
    head, clearance, step = map(_d, (tool.head_max_mm, q.clearance_mm, q.step_mm))
    opening, widest = map(_d, (tool.opening_min_mm, tool.opening_max_mm))
    required = head+2*clearance
    span = ((required+2*edge)/step).to_integral_value(rounding=ROUND_CEILING)*step
    start = lo+(hi-lo-span)/2
    wall = (across-err-bore-err)/2-2*ecc
    chord2 = (d-err)**2-(across+err+2*ecc)**2
    failures = {
        "safety": tool.safety != "pass",
        "axial_window": start-edge < lo or start+span+edge > hi,
        "opening": opening > widest or opening <= across+err,
        "slack": widest-across+err > _d(q.slack_max_mm) or widest >= d-err,
        "remaining_wall": wall < _d(q.wall_min_mm),
        "chord": across+err+2*ecc >= d-err or chord2 < _d(tool.contact_width_min_mm)**2,
    }
    return dict(issues=[k for k, fail in failures.items() if fail], start_mm=float(start), length_mm=float(span),
                minimum_wall_mm=float(wall), minimum_chord_mm=float(max(Decimal(0), chord2).sqrt()),
                needed_mm=float(required), guaranteed_band_mm=float(span-2*edge),
                window_margin_each_mm=float(start-edge-lo), opening_margin_mm=float(opening-across-err),
                maximum_slack_mm=float(widest-across+err), basis=tool.basis)


def _solid(q, tool, row):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from .learn.fastener_step import _cylinder, _walk
    from .learn.step_pair import _require_solid

    def cut(a, b):
        op = BRepAlgoAPI_Cut(a, b)
        if not op.IsDone():
            raise ValueError("sleeve cut failed")
        solid, = _walk(op.Shape(), TopAbs_SOLID)
        return _require_solid(solid)

    d, length, half = q.stock_mm, q.length_mm, tool.across_mm/2
    body = cut(_cylinder(0, length, d), _cylinder(-1, length+1, q.bore_mm))
    for y in (half, -d-half):
        box = BRepPrimAPI_MakeBox(gp_Pnt(-d, y, row["start_mm"]), 2*d, d, row["length_mm"])
        body = cut(body, box.Shape())
    return body


def plan_sleeve(q, built=None):
    if not 0 < q.window_mm[0] < q.window_mm[1] < q.length_mm or q.diameter_error_mm >= q.bore_mm:
        raise ValueError("require a positive bore and a tool window strictly between both ends")
    rows = {k: _screen(q, tool) for k, tool in q.options.items()}
    scores = {k: Priorities(t.residual_risk, t.total_cost_minor, t.manufacturing_difficulty,
                            t.installation_difficulty) for k, t in q.options.items() if not rows[k]["issues"]}
    decision = shortlist(scores, cost_field="total_cost_minor")
    result = dict(candidates=rows, comparison=decision, basis=q.basis, cost_basis=q.cost_basis,
                  issues=[], production_release=False, tool_fit_verified=False, load_verified=False,
                  purchase_authorized=False, status="hold")
    if decision["status"] != "preferred_for_review":
        result["issues"].append(decision["status"])
        return result
    key, = decision["preferred"]
    result["selected"] = key
    tool, row = q.options[key], rows[key]
    props = {"CADMCP_REVIEW": "hold", "CADMCP_SCOPE": "tool_clearance_trial"}
    if q.density:
        props["CADMCP_DensityBasis"] = q.density.basis
        result["specified_density"] = q.density.model_dump()
    part = PartSpec(name="SpannerSleeve", title="双扁位轴套", part_no=q.part_no, material=q.material,
                    surface_treatment=q.surface_treatment, properties=props,
                    material_density_kg_m3=q.density.kg_m3 if q.density else None, parameters=dict(
                        Length=q.length_mm, OD=q.stock_mm, Pilot=q.bore_mm, Flats=tool.across_mm,
                        FlatStart=row["start_mm"], FlatLength=row["length_mm"]),
                    base=dict(type="shaft", steps=[dict(length="Length", diameter="OD")],
                              bores=[dict(diameter="Pilot")],
                              opposed_flats=dict(across="Flats", offset="FlatStart", length="FlatLength")))
    result["checks"] = summarize(check_part(resolve_part(part)))
    if not result["checks"]["passed"]:
        result["issues"].append("part_rules")
        return result
    if q.built is not None:
        from hashlib import sha256
        from .hex_trial import compare_import
        from .learn.fastener_step import measure_opposed
        from .learn.step_pair import _read

        if not built or sha256(built).hexdigest() != q.built.sha256:
            raise ValueError("sleeve STEP digest mismatch")
        check = result["export_check"] = compare_import(_solid(q, tool, row), _read(built))
        if not check["matched"]:
            result["issues"].append("export_mismatch")
            return result
        measured = result["measured"] = measure_opposed(built)
        if measured["flat_bands"]["longest_mm"] < row["needed_mm"]:
            result["issues"].append("insufficient_measured_band")
            return result
    sheet = DrawingSpec(model=part.name, sheet="A3", projection="first_angle",
                        general_tolerance="", general_geometric_tolerance=None, surface_finish=None,
                        title_block=dict(Project=q.project, revision=q.revision, designer="AI", Quantity="1"),
                        notes=["轴起端为扁位定位基准。", "承载、配合公差及扳手进退待核。"]).for_ai()
    result["job"] = dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload())
    return result

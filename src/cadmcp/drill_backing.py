"""Trial through-relief backing for a plate with conical drill exits."""
import math
from itertools import combinations

from pydantic import Field

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .drill_limits import DrillLimits, PointFeed, _screen_one
from .handoff_trial import NativePart
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .module_board import BoardStep, _check_board
from .rules import check_part, summarize
from .selection_order import Priorities, shortlist
from .slot_layout import Allowance, Length, _d


class BackingOption(Strict):
    thickness_mm: Length
    relief_diameter_mm: Length
    residual_risk: int = Field(strict=True, ge=0)
    total_cost_minor: int | None = Field(default=None, strict=True, ge=0)
    manufacturing_difficulty: int = Field(strict=True, ge=0)
    installation_difficulty: int = Field(strict=True, ge=0)


class BackingAssembly(Strict):
    part_no: Label
    revision: Label
    workpiece: NativePart
    backing: NativePart


class BackingStudy(Strict):
    basis: Label = Field(max_length=512, description="装夹基准、工艺范围、候选风险和同批量同币种总成本的依据")
    group: Label
    cutter_mm: tuple[Length, Length]
    included_angle_deg: tuple[Length, Length]
    exit_diameter_mm: tuple[Length, Length]
    increment_mm: Length = Field(ge=1e-6)
    tip_error_mm: Allowance
    min_axial_gap_mm: Length
    min_radial_gap_mm: Length
    axis_error_mm: Allowance = Field(description="单孔相对基准位置误差及两板轴线相对偏心的共同保守上界")
    edge_loss_mm: Allowance = Field(description="垫板外缘相对基准的最大内缩量")
    thickness_pm_mm: Length
    diameter_pm_mm: Length
    min_web_mm: Length
    part_no: Label
    revision: Label
    material: Label
    surface_treatment: Label
    options: dict[Label, BackingOption] = Field(min_length=1, max_length=32)
    workpiece: BoardStep | None = None
    built: BoardStep | None = None
    assembly: BackingAssembly | None = None


def _job(req, option, length, width, centers):
    part = PartSpec(name="DrillBacking", title="钻孔避让垫板", part_no=req.part_no, material=req.material,
                    surface_treatment=req.surface_treatment,
                    parameters=dict(Length=length, Width=width, Thick=option.thickness_mm,
                                    Bore=option.relief_diameter_mm),
                    base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Length",
                                                                                 height="Width")),
                    features=[dict(feature="hole", name="Reliefs", type="simple", size="Bore",
                                   diameter_tolerance=dict(lower=-req.diameter_pm_mm, upper=req.diameter_pm_mm),
                                   positions=centers)])
    plate = resolve_part(part)
    rules = summarize(check_part(plate))
    if not rules["passed"]:
        return None, rules
    for size in ("A3", "A2", "A1", "A0"):
        drawing = DrawingSpec(model=part.name, name="DrillBacking_Holes", sheet=size, orientation="landscape",
                              part_left_reserve_mm=25, hole_table=True, overall_plus_minus_mm={"z": req.thickness_pm_mm},
                              title_block=dict(Project="DrillBacking", revision=req.revision, designer="AI",
                                               Quantity="1", QuantityLayout="GBAboveDescription"),
                              notes=["垫板与工件中心及长边方向对齐。", "仅供钻尖避让试验，禁止承载及投产。"]).for_ai()
        plan = plan_part_drawing(drawing, plate)
        if len(plan.hole_table) == len(centers) and not any(
                r["severity"] == "error" or r["rule"] == "D018" for r in check_drawing(plan)):
            return dict(part=part.model_dump(mode="json"), drawing=drawing.planning_payload()), rules
    return None, rules


def _verify_reliefs(solid, req, option, centers, top_entry, trial):
    """A cylinder covering the allowed opening and axis drift bounds the exposed cone."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    height = trial["protrusion_mm"][1]
    radius = req.exit_diameter_mm[1]/2 + req.axis_error_mm
    z = option.thickness_mm if top_entry else 0.
    inward = gp_Dir(0, 0, -1 if top_entry else 1)
    values = []
    for x, y in centers:
        axis = gp_Ax2(gp_Pnt(x, y, z), inward)
        tool = BRepPrimAPI_MakeCylinder(axis, radius, height).Solid()
        check = BRepExtrema_DistShapeShape(tool, solid)
        if not check.IsDone() or not math.isfinite(check.Value()):
            raise ValueError("cannot measure STEP relief clearance")
        values.append(check.Value())
    gap = min(values)-req.diameter_pm_mm/2
    return dict(envelope_radius_mm=radius, exposure_mm=height, nominal_gaps_mm=values,
                worst_gap_mm=gap, passed=gap >= req.min_radial_gap_mm-1e-7)


def _workpiece(data, model, h):
    from .learn.step_pair import _bounds, _read, _volume
    from .learn.step_shoulders import measure_step_shoulders

    shape = _read(data)
    box = model.bbox
    bounds = [(box.xmin, box.ymin, box.zmin), (box.xmax, box.ymax, box.zmax)]
    if (any(math.dist(a, b) > 1e-5 for a, b in zip(_bounds(shape), bounds, strict=True))
            or not math.isclose(model.volume_mm3, _volume(shape), rel_tol=1e-9, abs_tol=1e-6)):
        raise ValueError("workpiece STEP bounds or volume mismatch")
    rows = measure_step_shoulders(data)["point_exits"]
    angle = math.degrees(2*math.atan2(h.drill/2, h.drill_point_depth))
    if len(rows) != len(h.instances):
        raise ValueError("workpiece STEP point-exit count mismatch")
    found = []
    for inst in h.instances:
        far = [p-n*h.drill_point_exit_depth for p, n in zip(inst.xyz, inst.normal, strict=True)]
        matches = [i for i, row in enumerate(rows)
                   if math.dist(row["rim_center_mm"], inst.xyz) <= 1e-5
                   and math.dist(row["exit_center_mm"], far) <= 1e-5
                   and abs(row["pilot_diameter_mm"]-h.drill) <= 1e-5
                   and abs(row["straight_depth_mm"]-h.depth) <= 1e-5
                   and abs(row["included_angle_deg"]-angle) <= 1e-5
                   and abs(row["exit_diameter_mm"]-2*h.drill_point_exit_radius) <= 1e-5]
        if len(matches) != 1 or matches[0] in found:
            raise ValueError("cannot match each workpiece STEP point exit exactly once")
        found.append(matches[0])
    return shape, [rows[i]["exit_center_mm"] for i in found]


def _assembly_trial(part, req, result):
    fit = req.assembly
    if (fit.workpiece.file.casefold() != (part.name+".SLDPRT").casefold()
            or fit.backing.file.casefold() != "drillbacking.sldprt"
            or fit.workpiece.sha256 == fit.backing.sha256
            or fit.part_no.casefold() in (part.part_no.casefold(), req.part_no.casefold())):
        raise ValueError("distinct assembly number and matching native workpiece and backing files required")
    assembly = AssemblySpec(name="DrillSetup", part_no=fit.part_no, title="钻孔避让试装",
                            components=[dict(id="Workpiece", source="file:"+fit.workpiece.file,
                                             place=dict(mode="fixed")),
                                        dict(id="Backing", source="file:"+fit.backing.file,
                                             place=dict(mode="offset_csys", offset=result["source_from_backing_mm"]))])
    sheet = DrawingSpec(model=assembly.name, name="DrillSetup_Assembly", sheet="A3", orientation="landscape",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        sections="none", bom_table=True, balloons=True, balloon_view="front",
                        notes=["两板中心对齐，长边同向，检查各孔避让。",
                               "未含夹紧件和支承，禁止加工及投产。"],
                        title_block=dict(Project=assembly.name, revision=fit.revision, designer="AI")).for_ai()
    return dict(assembly=assembly.model_dump(mode="json"), drawing=sheet.planning_payload(),
                source_sha256={f.file: f.sha256 for f in (fit.workpiece, fit.backing)})


def plan_backing(part, drawing, req, built=None, workpiece=None):
    if req.assembly and (not req.built or not req.workpiece):
        raise ValueError("assembly trial requires both workpiece and backing STEP evidence")
    if (req.built is None) != (built is None) or (req.workpiece is None) != (workpiece is None):
        raise ValueError("provide geometry for each declared STEP source")
    model = resolve_part(part)
    if (drawing.model != part.name or part.name.casefold() == "drillbacking"
            or req.part_no.casefold() == part.part_no.casefold()):
        raise ValueError("match the source drawing and use a distinct backing identity")
    if (model.base_type != "extrude" or model.profile.shape != "rect" or model.profile.data.get("corner_radius")
            or any(f.feature != "hole" for f in part.features) or not summarize(check_part(model))["passed"]):
        raise ValueError("expected a checked rectangular workpiece with holes only")
    exits = [h for h in model.holes if h.drill_point_exit_depth is not None]
    if len(exits) != 1 or exits[0].name != req.group or exits[0].at is not None:
        raise ValueError("expected a single point-exit group on the stock face")
    h = exits[0]
    length, width, height = model.bbox.size
    pm = drawing.overall_plus_minus_mm.get("z")
    if not pm or pm >= height or not 1 <= len(h.instances) <= 128:
        raise ValueError("need explicit symmetric stock thickness tolerance and 1 to 128 exits")
    stock = tuple(float(_d(height)+sign*_d(pm)) for sign in (-1, 1))
    cx, cy = (model.bbox.xmax+model.bbox.xmin)/2, (model.bbox.ymax+model.bbox.ymin)/2
    centers = [[i.xyz[0]-cx, i.xyz[1]-cy] for i in h.instances]
    edge = min(min(length/2-abs(x), width/2-abs(y)) for x, y in centers)
    pitch = min((math.dist(a, b) for a, b in combinations(centers, 2)), default=math.inf)
    offset = req.axis_error_mm
    # The complete permitted exit must fit inside the smallest relief, even off centre.
    min_bore = _d(req.exit_diameter_mm[1])+2*(_d(offset)+_d(req.min_radial_gap_mm))+_d(req.diameter_pm_mm)
    result = dict(basis=req.basis, group=h.name, centers_mm=centers, stock_mm=list(stock),
                  min_nominal_relief_mm=float(min_bore), options={}, production_release=False,
                  purchase_authorized=False, pending=["clamping", "support_loads", "swarf", "setup_alignment",
                                                     "other_operations", "machine_clearance"])
    if workpiece is not None:
        source, measured = _workpiece(workpiece, model, h)
        result["workpiece_check"] = dict(sha256=req.workpiece.sha256, exits_mm=measured)
    else:
        result["pending"].append("workpiece_export")
    scores, jobs = {}, {}
    for key, option in req.options.items():
        diameter = _d(option.relief_diameter_mm)
        large = float(diameter+_d(req.diameter_pm_mm))
        thin = _d(option.thickness_mm)-_d(req.thickness_pm_mm)
        web = min(edge-large/2-offset-req.edge_loss_mm, pitch-large-2*offset)
        issues = []
        row = result["options"][key] = dict(issues=issues, min_web_mm=web, back_clearance_mm=float(thin),
                                            radial_margin_mm=float((diameter-min_bore)/2))
        if diameter < min_bore:
            issues.append("radial_clearance")
        if web < req.min_web_mm-1e-9:
            issues.append("relief_web")
        if thin <= 0:
            issues.append("stock_thickness")
            continue
        feed = PointFeed(increment_mm=req.increment_mm, tip_error_mm=req.tip_error_mm,
                         back_clearance_mm=float(thin), min_gap_mm=req.min_axial_gap_mm)
        limits = DrillLimits(basis=req.basis, stock_mm=stock, cutter_mm=req.cutter_mm,
                             included_angle_deg=req.included_angle_deg, depth_error_mm=0,
                             exit_diameter_mm=req.exit_diameter_mm, point_feed=feed)
        row["drill"] = _screen_one(part, h, limits)
        if row["drill"]["status"] != "axial_screen_passed":
            issues.append("drill_limits")
        if issues:
            continue
        job, row["rules"] = _job(req, option, length, width, centers)
        if not job:
            issues.append("backing_rules_or_layout")
            continue
        jobs[key] = job
        scores[key] = Priorities(option.residual_risk, option.total_cost_minor, option.manufacturing_difficulty,
                                 option.installation_difficulty)
    rank = result["comparison"] = shortlist(scores, cost_field="total_cost_minor")
    if rank["status"] != "preferred_for_review":
        if built is not None:
            raise ValueError("STEP comparison requires one preferred backing")
        return result
    key, = rank["preferred"]
    option = req.options[key]
    result["source_from_backing_mm"] = [cx, cy, model.bbox.zmin-option.thickness_mm
                                        if h.face == "top" else model.bbox.zmax]
    if built is not None:
        report = _check_board(built, length, width, option.thickness_mm, option.relief_diameter_mm, centers)
        report["sha256"] = req.built.sha256
        result["export_check"] = report
        if report["matched"]:
            trial = result["options"][key]["drill"]["point_feed"]["trial"]
            report["reliefs"] = _verify_reliefs(built, req, option, centers, h.face == "top", trial)
        if report["matched"] and workpiece is not None:
            from .learn.step_pair import _common, _mounted
            x, y, z = result["source_from_backing_mm"]
            positioned = _mounted(built, [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z]])
            report["overlap_mm3"] = _common(source, positioned)
        if (not report["matched"] or not report["reliefs"]["passed"]
                or not 0 <= report.get("overlap_mm3", 0) <= 1e-6):
            result["options"][key]["issues"].append("export_mismatch")
            rank.update(status="export_mismatch", preferred=[])
            return result
    else:
        result["pending"].append("native_export")
    result.update(selected=key, job=jobs[key])
    if req.assembly:
        result["assembly_trial"] = _assembly_trial(part, req, result)
        result["pending"].extend(["native_step_correspondence", "saved_assembly_mates", "native_interference"])
    return result

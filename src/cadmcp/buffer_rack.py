"""Plan a single row of lift-out circular buffers on a fully supported bench."""
import math
from decimal import Decimal

from pydantic import Field

from .buffer_withdrawal import RackWithdrawal, plan_withdrawal
from .drawing_delivery import Digest, Label
from .grip_drive import RackGrip, screen_rack_grip
from .guide_screw_check import RouteExport
from .feed_buffer import BufferStudy, _check_export, _d, _Natural, _options, _up
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .materials import density
from .parallel_fingers import FingerPair, check_finger, plan_fingers
from .product_family import Allowance
from .round_centering import CenteringTrial, center_trial
from .rules import check_part, summarize
from .selection_order import Priorities, shortlist


class RackBlank(Strict):
    basis: Label
    thickness_mm: Distance
    recess_mm: Distance
    risk: _Natural
    total_cost_minor: _Natural = Field(description="整块成品含加工的试算价，与料筒同币种")
    manufacturing: _Natural
    installation: _Natural


class RackCapture(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    plate: RouteExport
    cup: RouteExport


class FingerCapture(RackCapture):
    finger: RouteExport


class BufferRack(Strict):
    basis: Label = Field(description="全底面支承、静置分筒、逐只竖直装拆。说明支承额定载荷、取放包络及误差依据")
    part_no: Label
    assembly_no: Label
    material: Label
    surface_treatment: Label
    stations: list[Label] = Field(min_length=1, max_length=8, description="从左到右按工序锚点指定筒位")
    blanks: dict[Label, RackBlank] = Field(min_length=1, max_length=32)
    grid_mm: float = Field(strict=True, ge=0.001, le=100, allow_inf_nan=False)
    diameter_tol_mm: Distance
    position_error_mm: Allowance = Field(description="每个腔心相对理论值在板面上的最大径向误差")
    depth_tol_mm: Distance
    thickness_tol_mm: Distance
    outline_tol_mm: Distance = Field(description="相对理想板中心，每条外边的法向最大偏差")
    handling_error_mm: Allowance = Field(description="沿名义中心直线装入时，筒外圆轴线的最大水平偏移")
    sliding_clearance_mm: Distance
    max_play_mm: Distance = Field(description="筒中心相对实际腔心的最大允许单侧游隙")
    grip_overhang_mm: Distance = Field(description="逐个上提，夹具超出筒外周的径向尺寸，含摆差，始终在板面以上")
    lift_mm: Distance = Field(description="直提行程，含越过槽口的余量")
    min_lip_mm: Distance
    min_floor_mm: Distance
    min_web_mm: Distance
    min_edge_mm: Distance
    length_limit_mm: Distance
    width_limit_mm: Distance
    overhead_mm: Distance = Field(description="从台面量起，已预扣上方夹具和操作余量的净高")
    bench_limit_g: float = Field(strict=True, gt=0, le=1e9, allow_inf_nan=False)
    plate_allowance_g: Allowance
    capture: RackCapture | None = None
    withdrawal: RackWithdrawal | None = None
    withdrawal_capture: RackCapture | None = None
    jaws: FingerPair | None = None
    jaw_capture: FingerCapture | None = None
    centering: CenteringTrial | None = None
    centering_capture: FingerCapture | None = None
    grip: RackGrip | None = None


def _grid(value, pitch):
    return pitch*_up(value/pitch)


def _footprint(rack, study, layout):
    t = study.tolerance
    grid = _d(rack.grid_mm)
    cup = _d(layout["outside_mm"])
    high, low = cup+_d(t.outside_mm), cup-_d(t.outside_mm)
    loc, tol = _d(rack.position_error_mm), _d(rack.diameter_tol_mm)
    edge, gap = _d(rack.outline_tol_mm), _d(rack.sliding_clearance_mm)
    entry = loc+_d(rack.handling_error_mm)
    diameter = _grid(high+2*(entry+gap)+tol, grid)
    largest = diameter+tol
    play = (largest-low)/2
    # The cup may already be against the wall before the gripper arrives.
    # At that limit its outermost surface reaches the pocket boundary.
    reach = largest/2+loc
    grip = _d(rack.grip_overhang_mm)
    n = len(rack.stations)
    pitch = _grid(2*reach+max(_d(rack.min_web_mm), grip+gap), grid) if n > 1 else Decimal(0)
    end = _grid(reach+edge+max(_d(rack.min_edge_mm), grip+gap), grid)
    length, width = 2*end+(n-1)*pitch, 2*end
    dims = dict(diameter=diameter, pitch=pitch, length=length, width=width,
                entry_gap=(diameter-tol-high)/2-entry, play=play, edge=end-edge-reach,
                end_grip_gap=end-edge-reach-grip, max_length=length+2*edge, max_width=width+2*edge)
    if n > 1:
        dims.update(web=pitch-2*reach, grip_gap=pitch-2*reach-grip)
    return dims


def _loads(rack, study, buffer):
    loads = {}
    for recipe, keys in study.recipes.items():
        at = {study.products[k].operation_anchor: k for k in keys}
        ordered = [at[anchor] for anchor in rack.stations]
        payload = sum(_d(study.products[k].piece_upper_g)*buffer["charges"][k]["charge"] for k in ordered)
        loads[recipe] = (ordered, payload)
    return loads


def _screen_blank(rack, blank, layout, dims, loads, tare):
    issues = []
    thick, depth = _d(blank.thickness_mm), _d(blank.recess_mm)
    dt, dd = _d(rack.thickness_tol_mm), _d(rack.depth_tol_mm)
    floor = thick-dt-depth-dd
    lip = depth-dd
    rise = _d(layout["envelope"]["max_height_mm"])+thick+dt-lip
    if floor < _d(rack.min_floor_mm):
        issues.append("floor")
    if lip < _d(rack.min_lip_mm):
        issues.append("lip")
    if depth+dd+_d(rack.sliding_clearance_mm) > _d(rack.lift_mm):
        issues.append("lift")
    if rise+_d(rack.lift_mm) > _d(rack.overhead_mm):
        issues.append("overhead")
    for key, limit in (("play", rack.max_play_mm), ("max_length", rack.length_limit_mm),
                       ("max_width", rack.width_limit_mm)):
        if dims[key] > _d(limit):
            issues.append(key)
    n = len(rack.stations)
    volume = dims["max_length"]*dims["max_width"]*(thick+dt)
    # Even an infeasible through-cut cannot remove more than the full blank thickness.
    removal = min(thick+dt, max(Decimal(0), lip))
    volume -= Decimal("3.141592653589793")/4*(dims["diameter"]-_d(rack.diameter_tol_mm))**2*removal*n
    mass = volume*density(rack.material)/1_000_000+_d(rack.plate_allowance_g)
    cases = {}
    for recipe, (order, payload) in loads.items():
        gross = mass+n*tare+payload
        margin = _d(rack.bench_limit_g)-gross
        if margin < 0:
            issues.append("bench:"+recipe)
        cases[recipe] = dict(products=order, loaded_g=float(gross), margin_g=float(margin))
    return dict(issues=issues, basis=blank.basis, total_cost_minor=blank.total_cost_minor,
                min_floor_mm=float(floor), min_lip_mm=float(lip), plate_upper_g=float(mass), recipes=cases,
                lift_margin_mm=float(_d(rack.lift_mm)-depth-dd),
                overhead_margin_mm=float(_d(rack.overhead_mm)-rise-_d(rack.lift_mm)))


def _trial(line, rack, blank, dims, job):
    cup = job["part"]["name"]
    n = len(rack.stations)
    params = dict(LengthX=float(dims["length"]), WidthY=float(dims["width"]),
                  SeatDia=float(dims["diameter"]), Thick=blank.thickness_mm, Drop=blank.recess_mm)
    if n > 1:
        params["Pitch"] = float(dims["pitch"])
    pockets, refs = [], []
    components = [dict(id="Base", source="part:BufferBase", place=dict(mode="fixed"))]
    for i in range(n):
        x = f"Pitch*({2*i-n+1})/2" if n > 1 else 0
        tag = f"Seat{i+1}"
        pockets.append(dict(feature="pocket", name=tag, face="top", depth="Drop",
                            profile=dict(shape="circle", diameter="SeatDia", center=[x, 0])))
        refs.append(dict(name="CS_"+tag, origin=[x, 0, "Thick-Drop"]))
        components.append(dict(id=f"Cup{i+1}", source="part:"+cup, place=dict(to="Base.CS_"+tag)))
    plate = PartSpec(name="BufferBase", part_no=rack.part_no, title="分筒试装底座", material=rack.material,
                     surface_treatment=rack.surface_treatment, parameters=params, references=refs,
                     base=dict(type="extrude", thickness="Thick",
                               profile=dict(shape="rect", width="LengthX", height="WidthY")), features=pockets)
    checks = summarize(check_part(resolve_part(plate)))
    title = dict(Project=line.project, revision=line.revision, designer="AI")
    views = [dict(type=t) for t in ("front", "top", "left", "iso")]

    def mm(x):
        return format(_d(x).normalize(), "f")

    sheet = DrawingSpec(model=plate.name, sheet="A2", views=views, part_left_reserve_mm=32,
                        sections=[dict(kind="full", view="left", through=["Seat1"])],
                        title_block=dict(title, Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=["仅作静态试装，禁止投产。",
                               f"座孔直径±{mm(rack.diameter_tol_mm)}，深度±{mm(rack.depth_tol_mm)} mm。",
                               f"板厚±{mm(rack.thickness_tol_mm)} mm，底厚至少{mm(rack.min_floor_mm)} mm。",
                               f"相对板中心，各边偏差不大于{mm(rack.outline_tol_mm)} mm。",
                               f"各腔心相对理论位置偏移不大于{mm(rack.position_error_mm)} mm。"]).for_ai()
    assembly = AssemblySpec(name="BufferRack", part_no=rack.assembly_no, title="分筒备料试装", components=components)
    drawing = DrawingSpec(model=assembly.name, sheet="A2", views=views, sections="none", title_block=title,
                          notes=["仅作静态试装，禁止投产。", "底面全支承，分筒定数装入。",
                                 "逐只垂直取放，禁止带料搬运。", "取放工具、支承和防错另核。"]).for_ai()
    if not checks["passed"]:
        return dict(checks=checks)
    return dict(status="trial", checks=checks, jobs=[
        dict(part=plate.model_dump(mode="json"), drawing=sheet.planning_payload()), job],
        assembly=assembly.model_dump(mode="json"), assembly_drawing=drawing.planning_payload())


def _verify_capture(rack, blank, dims, layout, vessel, observed, *, pose=None, jaws=None, centered=False):
    from itertools import combinations
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .ir.assembly_resolve import matmul, rotate_xyz, same_frame, translate
    from .learn.step_pair import _common, _mounted
    from .learn.step_sections import _compare_solid

    parts, solids = observed
    capture = rack.jaw_capture if jaws else rack.withdrawal_capture if pose else rack.capture
    if centered:
        capture = rack.centering_capture
    report = dict(matched=False, errors=[], exports={}, occurrences=[], overlaps=[])
    length, width = float(dims["length"]), float(dims["width"])
    floor = blank.thickness_mm-blank.recess_mm
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, blank.thickness_mm).Solid()
    centers = [(i-(len(rack.stations)-1)/2)*float(dims["pitch"]) for i in range(len(rack.stations))]
    targets = [("plate", None, translate(0, 0, 0))]
    for x, station in zip(centers, rack.stations, strict=True):
        axis = gp_Ax2(gp_Pnt(x, 0, floor), gp_Dir(0, 0, 1))
        cut = BRepPrimAPI_MakeCylinder(axis, float(dims["diameter"])/2, blank.recess_mm+1).Solid()
        plate = BRepAlgoAPI_Cut(plate, cut).Shape()
        origin = pose["center_mm"] if pose and station == pose["station"] else (x, 0, floor)
        targets.append(("cup", station, translate(*origin)))
    report["exports"]["plate"] = _compare_solid(solids["plate"], plate)
    report["exports"]["cup"] = _check_export(solids["cup"], vessel, layout)
    if jaws:
        report["exports"]["finger"] = check_finger(solids["finger"], rack.jaws, jaws["selected"])
        for i, center in enumerate(jaws["pose"]["origins_mm"], 1):
            axis = rotate_xyz(0, 0, 90 if i > 2 else 0)
            targets.append(("finger", f"Finger{i}", matmul(translate(*center), axis)))
    report["errors"].extend(k+"_geometry" for k, row in report["exports"].items() if not row["matched"])
    remaining = dict(parts)
    mounted = {}
    for role, station, frame in targets:
        entry = getattr(capture, role)
        matches = [(name, pose) for name, (path, config, pose) in remaining.items()
                   if (path, config) == (entry.native, entry.configuration) and same_frame(pose, frame)]
        if len(matches) != 1:
            report["errors"].append("pose:"+(station or role))
            continue
        name, pose = matches[0]
        del remaining[name]
        report["occurrences"].append(dict(role=role, station=station, name=name, origin_mm=[r[3] for r in pose[:3]]))
        mounted[name] = _mounted(solids[role], pose[:3])
    if remaining:
        report["errors"].append("unmatched_occurrences")
    if not report["errors"]:
        for a, b in combinations(mounted, 2):
            volume = _common(mounted[a], mounted[b])
            report["overlaps"].append(dict(pair=[a, b], volume_mm3=volume))
            if not 0 <= volume <= 1e-6:
                report["errors"].append("overlap")
    if centered and not report["errors"]:
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape

        cup, = [row["name"] for row in report["occurrences"]
                if row["role"] == "cup" and row["station"] == jaws["pose"]["station"]]
        contacts = report["contacts"] = []
        for row in report["occurrences"]:
            if row["role"] != "finger":
                continue
            query = BRepExtrema_DistShapeShape(mounted[row["name"]], mounted[cup])
            if not query.IsDone() or not query.NbSolution() or query.InnerSolution():
                raise ValueError("unresolved contact on centered assembly")
            distance = query.Value()
            if distance < 0 or not math.isfinite(distance):
                raise ValueError("invalid finger clearance")
            contacts.append(dict(finger=row["name"], cup=cup, gap_mm=distance))
            if distance > 1e-6:
                report["errors"].append("contact:"+row["station"])
        if len(contacts) != 4:
            report["errors"].append("contact_count")
    report["matched"] = not report["errors"]
    return report


def plan_rack(line, study: BufferStudy, rack: BufferRack, buffer, observed=None, lifted=None, opened=None,
              centered=None, bridge=None, guides=None):
    if rack.withdrawal and not rack.capture:
        raise ValueError("verify the seated rack before withdrawal")
    if rack.withdrawal_capture and (not rack.withdrawal or lifted is None
                                    or rack.capture.assembly_sha256 == rack.withdrawal_capture.assembly_sha256):
        raise ValueError("separate withdrawal trial and pose readback required")
    if rack.jaws and not rack.withdrawal_capture:
        raise ValueError("verify the transfer pose before sizing fingers")
    if rack.jaw_capture and (not rack.jaws or opened is None or rack.jaw_capture.assembly_sha256 in {
            rack.capture.assembly_sha256, rack.withdrawal_capture.assembly_sha256}):
        raise ValueError("separate open finger assembly readback required")
    if rack.centering and not rack.jaw_capture:
        raise ValueError("verify the opening trial before reusing its fingers")
    if rack.centering_capture and (not rack.centering or centered is None or
                                   rack.centering_capture.assembly_sha256 in {
                                       rack.capture.assembly_sha256, rack.withdrawal_capture.assembly_sha256,
                                       rack.jaw_capture.assembly_sha256}):
        raise ValueError("separate four-finger readback required")
    if rack.grip and not rack.centering_capture:
        raise ValueError("grip screening requires verified four-finger contact")
    if not study.tolerance or not study.built or not buffer.get("export", {}).get("matched"):
        raise ValueError("require tolerance limits and verified nominal buffer STEP")
    if len({study.part_no.strip().casefold(), rack.part_no.strip().casefold(), rack.assembly_no.strip().casefold()}) != 3:
        raise ValueError("use distinct part and assembly numbers")
    if sorted(rack.stations) != sorted({v.operation_anchor for v in study.products.values()}):
        raise ValueError("each feed must have exactly one rack station")
    layout = buffer["proposals"][buffer["selected"]]
    dims = _footprint(rack, study, layout)
    loads = _loads(rack, study, buffer)
    trials, scores = {}, {}
    for key, blank in rack.blanks.items():
        row = _screen_blank(rack, blank, layout, dims, loads, _up(_d(layout["tare_budget_g"])))
        trials[key] = row
        if not row["issues"]:
            scores[key] = Priorities(blank.risk, blank.total_cost_minor, blank.manufacturing, blank.installation)
    ranking = shortlist(scores, cost_field="total_cost_minor")
    result = dict(status="unresolved", selected=None, jobs=[], stations=rack.stations, basis=rack.basis,
                  process_sha256=buffer["process_sha256"], cup_sha256=study.built.sha256,
                  cup=buffer["selected"], currency=study.currency,
                  footprint_mm={k: float(v) for k, v in dims.items()}, comparison=ranking, proposals=trials,
                  production_release=False, native_executed=False, purchase_authorized=False,
                  unresolved=[*buffer["unresolved"], "需实测腔口、支承强度与刚度、抗倾覆、取放路径和防混料。仅核竖直段，未核横移。"])
    if ranking["status"] != "preferred_for_review":
        if rack.capture:
            raise ValueError("no unique rack trial to compare")
        return result
    key, = ranking["preferred"]
    blank = rack.blanks[key]
    if rack.capture:
        if observed is None:
            raise ValueError("rack assembly readback required")
        vessel = _options(study)[buffer["selected"]]
        proof = _verify_capture(rack, blank, dims, layout, vessel, observed)
        result["capture_check"] = proof
        if not proof["matched"]:
            return result
    result.update(_trial(line, rack, blank, dims, buffer["jobs"][0]))
    if result["status"] != "trial":
        return result
    result["selected"] = key
    if not rack.withdrawal:
        return result

    def withhold():
        result.update(status="unresolved", jobs=[], selected=None)
        result.pop("assembly")
        result.pop("assembly_drawing")
        move.pop("pose", None)
        return result

    move = result["withdrawal"] = plan_withdrawal(rack, blank, dims, layout, result)
    if rack.withdrawal_capture:
        if not move.get("pose"):
            raise ValueError("no unique withdrawal trial to compare")
        proof = _verify_capture(rack, blank, dims, layout, vessel, lifted, pose=move["pose"])
        move["capture_check"] = proof
        if not proof["matched"]:
            move["status"] = "unresolved"
            move["issues"].append("pose_mismatch")
    if move["status"] != "trial":
        return withhold()
    result["unresolved"] = [
        *buffer["unresolved"], "需实测腔口、支承强度与刚度、抗倾覆、取放路径和防混料。"
        "横移避障只覆盖同排邻筒和指定的全高禁入柱。", *move["unresolved"]]
    if not rack.jaws:
        return result
    pair = result["jaws"] = plan_fingers(rack, blank, dims, layout, result)
    result["unresolved"].extend(pair["unresolved"])
    if rack.jaw_capture:
        if not pair.get("pose"):
            raise ValueError("no unique jaw trial to compare")
        proof = _verify_capture(rack, blank, dims, layout, vessel, opened, jaws=pair)
        pair["capture_check"] = proof
        if not proof["matched"]:
            pair.pop("pose")
            pair.update(status="unresolved", issues=["jaw_mismatch"])
    if pair["status"] != "trial":
        return withhold()
    if not rack.centering:
        return result
    alignment = result["centering"] = center_trial(rack, dims, layout, result)
    result["unresolved"].extend(alignment["unresolved"])
    if rack.centering_capture:
        if not alignment.get("pose"):
            raise ValueError("no four-finger trial to compare")
        proof = _verify_capture(rack, blank, dims, layout, vessel, centered, jaws=alignment, centered=True)
        alignment["capture_check"] = proof
        if not proof["matched"]:
            alignment.pop("pose")
            alignment.update(status="unresolved", issues=["centering_mismatch"])
    if alignment["status"] != "trial":
        pair.pop("pose")
        return withhold()
    if rack.grip:
        grip = result["grip"] = screen_rack_grip(rack, study, layout, alignment, pair, centered, bridge, guides)
        result["unresolved"].extend(grip["unresolved"])
        if not grip["selected"]:
            alignment.pop("pose")
            pair.pop("pose")
            return withhold()
    return result

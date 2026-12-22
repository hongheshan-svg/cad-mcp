"""Fixed witness poses for a screened, occupied row. No motion commands."""
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt

from .drawing_delivery import Digest, Label
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict
from .learn.tripod import Coordinate, Distance, _matrix
from .receiver_bank import ReceiverCatalog
from .receiver_cycle import ReceiverCycle, cycle_inputs

Pose = Literal["landing", "open", "raised", "crossing", "nearest", "released", "withdrawn", "parallel"]


class NativePart(Strict):
    file: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,79}\.SLDPRT$", description="当前变更内已有的单零件文件名")
    sha256: Digest


class PickupPath(Strict):
    basis: Label = Field(description="复用一件无导柱三点承托作上位承接试件的安装和出入空间依据")
    park_offsets_y_mm: list[Coordinate] = Field(min_length=1, max_length=6,
        description="各候选停放位置相对于接料位的有符号 Y 位移，须让整件退出已建模范围")
    compact_step_mm: Distance | None = Field(None, description="允许在同向候选范围内缩短接料行程时的整步长，mm")
    serial_allowance_ms: Annotated[StrictInt, Field(gt=0, le=86_400_000)] | None = Field(
        None, description="单独分给承接机构水平往返的时间预算，ms。仅反算平均速度和理想加速度的独立下限")
    cycle: ReceiverCycle | None = None
    undertravel_mm: Distance = Field(description="承接试件沿 Y 插入时低于接料面的距离，mm")


class ArrayCapture(Strict):
    build: Label = Field(description="cad_build_assembly 整排建模返回 JSON，含总装图号、BOM、外形及实例映射")
    build_sha256: Digest
    structure: Label = Field(description="整排 SW 两层装配结构 JSON")
    structure_sha256: Digest
    assembly_sha256: Digest = Field(description="整排原生装配文件摘要")
    configuration: Label
    module_sha256: Digest = Field(description="工作区重绑后的子装配摘要，与导入前的单站摘要分列")


class BridgeArray(Strict):
    part_no: Label = Field(description="整排接料连接试装独立图号")
    revision: Label
    capture: ArrayCapture | None = None


class ParallelCells(Strict):
    bridge_array: BridgeArray | None = Field(None, description="按已核单站子装配试排全部工位，统一名义退出姿态")
    catalog: ReceiverCatalog | None = Field(None, description="与工位板 receiver_bank 配套的同外形接料轴工作点及机身占地")
    witness_position: Literal["withdrawn", "withdraw_stop"] = Field("withdrawn",
        description="名义退出终点或带件异常制停越程边界。后者要求给出试算制停条件")
    basis: Label = Field(description="相同单元独立供料、卸件、驱动和错峰方式，含外部等待与安装占地依据")
    resources: Literal["independent", "shared", "unknown"] = Field("unknown",
        description="仅 independent 允许按独立单元计算。共用移载、供料、回程或卸件需另排资源冲突")
    max_cells: Annotated[StrictInt, Field(ge=2, le=6)]
    reserve_ms: Annotated[StrictInt, Field(ge=0, le=86_400_000)] = Field(description="每次投件另留的分流、复位和等待预算")
    gap_mm: Distance = Field(description="相邻单元全程包络间的最小净空，含安装偏差及所需维护空间")
    pitch_step_mm: Distance = Field(description="沿世界 X 排布的中心距增量")
    envelope_mm: tuple[Distance, Distance, Distance] = Field(description="可用长、宽、高，扣除外围设施和安装预留后")


class HandoffTrial(Strict):
    basis: Label = Field(description="实体角色、模拟材料、初始装载、活动站与上位交接依据")
    assembly_no: Label
    occupancy: list[Label] = Field(min_length=2, max_length=24, description="按物理站号依次指定每站产品名")
    station: Annotated[StrictInt, Field(ge=1, le=24)]
    pick: PickupPath | None = None
    parallel: ParallelCells | None = Field(None, description="按原工艺投件间隔试排多套独立单元，逐站复算交接与越站")
    trace_index: StrictBool = Field(default=False, description="计算至下一站空爪直线横移的最小间隙区间并生成近点复验姿态")
    trial_material: Label = Field(description="导入几何的试验材料，仅用于试装模型，不回写载荷依据")
    reuse: dict[Digest, NativePart] = Field(default_factory=dict, max_length=64,
        description="按 STEP 摘要指定当前工作区中的原生零件，复开导出比对后方可复用")


def _rigid(pose):
    return [*pose[:3], [0., 0., 0., 1.]]


def _placement(pose):
    angles = euler_xyz(pose)
    offset = [r[3] for r in pose[:3]]
    if not same_frame(pose, matmul(translate(*offset), rotate_xyz(*angles))):
        raise ValueError("invalid trial placement")
    return dict(mode="fixed", offset=offset, rotate=angles)


def plan_handoff(request, trial, report):
    from .row_transfer import _product_pose

    board = request.board
    drive = report.get("drive", {})
    stack = report.get("stack", {})
    route = drive.get("traverse", {})
    transfer = route.get("transfer", {})
    handoff = transfer.get("handoff")
    if (not handoff or handoff["failed_checks"] or route["issues"] or drive["issues"] or stack["issues"]
            or not report.get("assembly") or not report.get("jobs") or "job" not in drive
            or not all(stack.get(k, {}).get("matched") for k in
                       ("export_check", "rest_export_check", "pose_check", "joint_check"))
            or not drive.get("export_check", {}).get("matched") or not report["board"]["export_check"]["matched"]
            or not all(drive.get("mount_check", {}).get(k, {}).get("matched") for k in ("tool", "carriage"))):
        raise ValueError("require a screened handoff with verified stack, rest and adapter exports")
    row, axis = board.product_row, board.drive
    spec, cap = axis.transfer, board.stack.capture
    variants = {v.name: v for v in row.variants}
    stations = handoff["station_x_mm"]
    if (len(stations) != len(trial.occupancy) or trial.station > len(stations)
            or set(trial.occupancy)-variants.keys()):
        raise ValueError("provide one registered variant per station and a valid active station")
    sources, by_digest = {}, {}

    def source(key, title, file, digest):
        if digest in by_digest:
            return by_digest[digest]
        native = trial.reuse.get(digest)
        name = native.file if native else "Witness"+key+".SLDPRT"
        if name.casefold() in {s["file"].casefold() for s in sources.values()}:
            raise ValueError("native name collision in handoff")
        sources[key] = dict(file=name, step=file, step_sha256=digest, title=title,
                            part_no=trial.assembly_no+"-"+key, reuse_sha256=native.sha256 if native else None)
        by_digest[digest] = "file:"+name
        return by_digest[digest]

    def register(key, title, ref):
        return source(key, title, ref.file, ref.sha256)

    plates = {"part:ModuleBoard": register("Board", "工位板", board.built),
              "part:StationRest": source("Rest", "承托", cap.rest.step, cap.rest.step_sha256),
              "part:StationRiser": source("Riser", "立板", cap.riser_step, cap.riser_step_sha256)}
    if cap.gauge:
        plates["part:FitGauge"] = source("Gauge", "紧固量规", cap.gauge.step, cap.gauge.step_sha256)
    fixed = []
    base = translate(0, 0, handoff["stack_base_z_mm"])
    for it in report["assembly"]["components"]:
        place = it["place"]
        if (it["source"] not in plates or it.get("array") or place["to"] != "ASM.CS_Origin"
                or place["align"] != "CS_Origin" or place["mode"] != "fixed"):
            raise ValueError("expected a flat stack with explicit poses")
        frame = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        fixed.append(dict(id=it["id"], source=plates[it["source"]], place=_placement(matmul(base, frame))))
    for i, obj in enumerate(spec.obstacles, 1):
        key = f"Stop{i}"
        fixed.append(dict(id=key, source=register(key, f"障碍试件{i}", obj), place=_placement(_matrix(obj.transform))))
    head = [("Adapter", register("Adapter", "横移接板", axis.adapter.built), translate(0, 0, 0))]
    for k, title, ref in (("tool", "工具试件", axis.adapter.tool),
                          ("carriage", "滑台试件", axis.ratings[drive["selected"]].carriage)):
        head.append((k.title(), register(k.title(), title, ref), _rigid(drive["mount_check"][k]["pose_mm"])))
    pads = [(register(f"Pad{i}", f"指垫{i}", v), _rigid(_matrix(v.transform)))
            for i, v in enumerate((spec.jaws.negative, spec.jaws.positive), 1)]
    products = {v.name: (register(f"Work{i}", f"试验工件{i}", v), _rigid(_matrix(v.transform)))
                for i, v in enumerate([*row.variants, *row.shared], 1)
                if v.name in trial.occupancy or v in row.shared}
    if trial.reuse.keys()-by_digest.keys():
        raise ValueError("unused native reuse binding")

    order = route["alternatives"][route["selected"]]["stations"]
    active = trial.station
    next_station = order[(order.index(active)+1) % len(order)]
    sx = stations[active-1]
    mid = (sx+stations[next_station-1])/2
    x, y, z = axis.moments.product_datum_mm
    drop = spec.lift.drop_mm
    stroke = transfer["grips"][trial.occupancy[active-1]]["stroke_mm"]
    poses = {}
    for phase, name, title in (("landing", "GripSeat", "下位夹紧试装"), ("open", "OpenSeat", "下位松开"),
                               ("raised", "GripRaised", "带件上升到位"), ("crossing", "OpenCross", "空爪横移中点")):
        items = list(fixed)
        crossing = phase == "crossing"
        head_pose = translate((mid if crossing else sx)-x, -y, -z)
        for key, src, frame in head:
            items.append(dict(id=key, source=src, place=_placement(matmul(head_pose, frame))))
        for i, (src, frame) in enumerate(pads):
            dx = stroke[i]*(1-2*i) if phase in ("landing", "raised") else 0.
            dz = -drop if phase in ("landing", "open") else 0.
            pad = matmul(head_pose, matmul(translate(dx, 0, dz), frame))
            items.append(dict(id=f"Finger{i+1}", source=src, place=_placement(pad)))
        for i, (station, variant) in enumerate(zip(stations, trial.occupancy, strict=True), 1):
            level = 0 if i == active and phase == "raised" else -drop
            frame = _rigid(_product_pose(row, drive["direction"], (station, 0, level)))
            for j, item in enumerate([variants[variant], *row.shared]):
                src, tf = products[item.name]
                items.append(dict(id=f"Load{i}_{j}", source=src, place=_placement(matmul(frame, tf))))
        if len(items) > 128:
            raise ValueError("exceeds flat assembly readback limit")
        number = trial.assembly_no if phase == "landing" else trial.assembly_no+"-"+phase
        asm = AssemblySpec(name=name, title=title, part_no=number, components=items)
        poses[phase] = asm.model_dump(mode="json")
    sheet = DrawingSpec(model="GripSeat", sheet="A2", sections="none", balloon_view="front",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI"),
                        notes=["仅下位夹紧姿态，禁止投产。", "不含驱动连接、管线及防护。", "模拟工件和材料，禁止采购。"]).for_ai()
    extra = {}
    if trial.pick:
        names = [trial.occupancy[active-1], *(v.name for v in row.shared)]
        seat, = [i for i, name in enumerate(names) if name in handoff["contact_parts"]]
        extra["pick_path"] = dict(**trial.pick.model_dump(mode="json"), seat_role=f"Load{active}_{seat}",
                                  gap_mm=spec.gap_mm, drop_mm=drop, stroke_mm=stroke,
                                  pad_diameter_mm=row.rest.pad_diameter_mm,
                                  minimum_patch_mm2=spec.jaws.minimum_patch_mm2)
        if row.rest.pressure and not trial.pick.cycle:
            raise ValueError("a pressure-screened receiver requires cycle conditions for replay")
        if trial.pick.cycle:
            if trial.pick.cycle.center_error_mm < row.edge_allowance_mm:
                raise ValueError("center error must cover the placement allowance")
            if row.shared:
                raise ValueError("receiver cycle requires a single homogeneous workpiece without shared bodies")
            extra["pick_path"]["schedule"] = cycle_inputs(trial.pick.cycle, axis, route, report["service"], row.rest)
            if row.rest.pressure:
                from .pad_pressure import pressure_inputs

                inputs = pressure_inputs(row.rest, axis, report["product_row"]["measured"])
                extra["pick_path"]["pressure"] = inputs[trial.occupancy[active-1]]
    return dict(**extra, sources=sources, poses=poses, assembly_drawing=sheet.planning_payload(), basis=trial.basis,
                active=active, next_station=next_station, crossing_x_mm=mid, occupancy=trial.occupancy,
                **(dict(index_path=dict(station_x_mm=[sx, stations[next_station-1]], gap_mm=spec.gap_mm))
                   if trial.trace_index else {}),
                motion_verified=False, production_release=False, purchase_authorized=False)


def check_pose(assembly, sources, snapshot, clash, path):
    from .learn.screw_routes import flat_parts

    root, = [v for v in snapshot["native"] if not v["path"]]
    file, config = root["definition"].rsplit("|", 1)
    digests = snapshot["native_sha256"]
    _, parts = flat_parts(snapshot, config, digests[file])
    expected = {path.parent/v["file"]: v for v in sources.values()}
    if (Path(file) != path or Path(clash["file"]) != path or clash["native_sha256"] != digests
            or {Path(f) for f in clash["references"]} != set(expected)
            or clash["method"] != "exact" or clash.get("ok") is not True
            or clash.get("count") != len(clash["interferences"])):
        raise ValueError("inconsistent native structure or interference observation")
    issues, matched = [], {}
    for component in assembly["components"]:
        ref = path.parent/component["source"].removeprefix("file:")
        src = expected[ref]
        place = component["place"]
        pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        found = [k for k, (f, cfg, actual) in parts.items() if Path(f) == ref and cfg == src["configuration"]
                 and digests[f] == src["native_sha256"] and same_frame(actual, pose, tol=1e-5)]
        if len(found) != 1:
            issues.append(component["id"]+"_pose")
            continue
        matched[component["id"]] = found[0]
        parts.pop(found[0])
    if parts:
        issues.append("unexpected_instances")
    if clash["interferences"] or clash.get("unconfirmed_interferences") != []:
        issues.append("interference_review")
    return dict(matched=not issues, issues=issues, occurrences=matched, configuration=config,
                assembly_sha256=digests[file], motion_verified=False, production_release=False)


def measure_pose_gaps(trial, phase, snapshot, occurrences, load):
    """Distances to primary workpieces at one verified pose, never swept clearance."""
    import math
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from .learn.step_pair import _bounds, _mounted

    locations = {v["path"][0]: v["matrix_mm"] for v in snapshot["locations"]}
    refs = {c["id"]: c["source"].removeprefix("file:") for c in trial["poses"][phase]["components"]}
    sources = {s["file"]: s for s in trial["sources"].values()}
    bodies = {}

    def placed(role):
        file = refs[role]
        if file not in bodies:
            bodies[file] = load(sources[file])
        return _mounted(bodies[file], locations[occurrences[role]][:3])

    def distance(a, b):
        query = BRepExtrema_DistShapeShape(a, b)
        if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
            raise ValueError("missing fixed pose distance")
        return query.Value()

    fingers = [placed("Finger1"), placed("Finger2")]
    low = [_bounds(f)[0][2] for f in fingers]
    active = trial["active"]
    stations = range(1, len(trial["occupancy"])+1) if phase in ("crossing", "nearest") else [active]
    gaps = {}
    for i in stations:
        role = f"Load{i}_0"
        body = placed(role)
        high = _bounds(body)[1][2]
        gaps[role] = dict(finger_distance_mm=[distance(f, body) for f in fingers],
                          finger_low_minus_top_mm=[z-high for z in low])
        if i == active:
            gaps[role]["rest_distance_mm"] = distance(body, placed(f"Rest_{i}"))
            if phase in ("released", "withdrawn"):
                contact = trial["pick_path"]["seat_role"]
                gaps[role].update(receiver_contact_role=contact,
                                  receiver_distance_mm=distance(placed(contact), placed("Receiver")))
    return dict(primary_workpieces=gaps, basis="verified_step_at_native_pose", swept=False)

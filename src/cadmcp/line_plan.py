"""Process handoffs and a single shared handler visiting identical nests cyclically."""
from collections import defaultdict
from graphlib import TopologicalSorter
import re
from typing import Annotated

from pydantic import Field, StrictInt

from .drawing_delivery import Digest, Label
from .handling_case import HandlingCase
from .ir.common import Strict
from .module_board import ModuleBoard
from .row_registration import RowRegistration
from .process_diagram import FlowDiagram
from .shared_stage import Changeover, SharedStage, channel_floor, channel_plan, lot_plan
from .station_input import FeedWindow, ProcessScenario, _feed_window, line_cycle_seconds, process_routes

Count = Annotated[StrictInt, Field(ge=1, le=128)]


class ModuleObservation(Strict):
    basis: Label = Field(description="说明为什么所选组件的一个实例对应一组工艺模块")
    assembly: Label
    assembly_sha256: Digest
    configuration: Label
    snapshot: Label
    snapshot_sha256: Digest
    section: Label | None = Field(None, description="快照包含多个装配时指定顶层键")
    parent: Label | None = Field(None, description="完整父实例路径，斜杠分隔。省略时只统计顶层")
    module_model: Label = Field(description="快照中直接子组件的完整模型路径")
    module_configuration: Label
    registration: RowRegistration | None = None


def observed_modules(spec, snapshot):
    """Count physical occurrences in one resolved parent, never nested BOM rows."""
    data = snapshot[spec.section] if spec.section else snapshot
    if (data["source_sha256"] != spec.assembly_sha256 or data["model"] != spec.assembly
            or data["configuration"] != spec.configuration or data["missing_active"] != []
            or data["outside_copies"] != []):
        raise ValueError("expected the pinned, resolved assembly configuration")
    rows = data["occurrences"]
    if not isinstance(rows, list):
        raise ValueError("expected an occurrence list")
    index = {}
    for row in rows:
        key = row["instance"]
        if (not isinstance(key, str) or not all(key.split("/")) or key in index
                or type(row["suppressed"]) is not bool):
            raise ValueError("ambiguous assembly occurrence or suppression")
        index[key] = row
    parent = spec.parent or ""
    ancestor = parent
    while ancestor:
        if ancestor not in index or index[ancestor]["suppressed"]:
            raise ValueError("missing or suppressed module parent")
        ancestor = ancestor.rpartition("/")[0]
    active, suppressed = _children(index, parent, spec.module_model, spec.module_configuration)
    if not 1 <= len(active) <= 128:
        raise ValueError("expected one to 128 active modules in the selected scope")
    return dict(active=len(active), instances=sorted(active), suppressed=sorted(suppressed),
                parallelism_verified=False, channel_count_verified=False, child_geometry_verified=False)


def _children(index, parent, model, configuration):
    active, suppressed = [], []
    for key, row in index.items():
        if key.rpartition("/")[0] != parent:
            continue
        if model not in (row["saved_path"], row.get("loaded")):
            continue
        if row["suppressed"]:
            suppressed.append(key)
        elif row["saved_path"] != model or row.get("loaded") != model:
            raise ValueError("module reference differs from loaded model")
        elif row["configuration"] != configuration:
            raise ValueError("mixed active module configurations require separate study")
        else:
            active.append(key)
    return active, suppressed


def registration_scope(request, report, snapshot):
    obs = request.service.observation
    spec = obs.registration
    data = snapshot[obs.section] if obs.section else snapshot
    index = {r["instance"]: r for r in data["occurrences"]}
    if len({obs.module_model, spec.plate.model, spec.support.model}) != 3:
        raise ValueError("distinguish working modules, supports and base plate")
    plates, posts = [_children(index, obs.parent or "", v.model, v.configuration)[0]
                     for v in (spec.plate, spec.support)]
    actual = report["service"]["observation"]
    if len(plates) != 1 or not 2 <= len(posts) <= 24 or actual["active"] < 2:
        raise ValueError("expected one base plate, 2 to 24 supports and at least two modules")
    seat = None
    if ref := spec.work_seat:
        if ref.model in (obs.module_model, spec.plate.model, spec.support.model):
            raise ValueError("expected a separate work seat")
        seat, = _children(index, obs.parent or "", ref.model, ref.configuration)[0]
    contacts = {}
    if ref := spec.work_contact:
        if not seat or ref.model in (obs.module_model, spec.plate.model, spec.support.model, spec.work_seat.model):
            raise ValueError("expected a separate work seat and a contact part inside each module")
        for module in actual["instances"]:
            children, _ = _children(index, module, ref.model, ref.configuration)
            if len(children) != 1:
                raise ValueError("expected one active contact per module")
            contacts[module] = children[0]
    if spec.contact_panel and (not contacts or not actual["declared_count"]):
        raise ValueError("panel requires contact geometry and a declared station count")
    if spec.contact_passages and not spec.contact_panel:
        raise ValueError("passage trial requires an independent contact panel")
    if spec.contact_thread and not spec.contact_panel:
        raise ValueError("thread trial requires an independent contact panel")
    hardware = []
    if ref := spec.contact_hardware:
        if (not contacts or ref.model in (spec.work_contact.model, spec.work_seat.model,
                                         spec.plate.model, spec.support.model, obs.module_model)):
            raise ValueError("expected separate hardware inside a module with a registered contact")
        for module in actual["instances"]:
            hardware.extend(_children(index, module, ref.model, ref.configuration)[0])
        if not 1 <= len(hardware) <= 256:
            raise ValueError("expected one to 256 active instances of the selected hardware")
    return index, actual["instances"], posts, plates[0], seat, contacts, hardware


def register_observation(request, report, scope, plate, support, built, saved=None, seat_data=None,
                         contact_data=None, panel_export=None, hardware_data=None):
    from .row_registration import compare_rows

    spec = request.service.observation.registration
    actual = report["service"]["observation"]
    index, modules, posts, base, seat, contacts, hardware = scope
    poses = (saved["transform_mm"] if saved else
             {k: index[k]["transform_mm"] for k in [*modules, *posts, base, *contacts.values(), *hardware]})
    result = compare_rows(spec, poses, modules, posts, base, plate, support, built, request.project, request.revision)
    if saved:
        result["saved_poses"] = saved
        report["unresolved"].append("整机与子装配存档只交叉核对指定位置，未验证实时重建、柔性运动及其他构型")
    actual["registration"] = result
    if actual["declared_count"] is not None and result["different_pitch"] is not None:
        result["at_observed_pitch"] = dict(count=actual["declared_count"], fit_verified=False,
                                           span_mm=(actual["declared_count"]-1)*result["modules"]["pitch_mm"])
    if seat:
        from .row_footprint import check_footprint, screen_stock

        frame = poses[seat] if saved else index[seat]["transform_mm"]
        result["work_seat"] = check_footprint(result, frame, seat_data, actual["declared_count"])
        screen_stock(result["work_seat"], result["modules"]["pitch_mm"], seat_data)
        if contacts:
            from .row_contact_panel import compare_contacts

            result["work_seat"]["contact"] = compare_contacts(
                result, contacts, poses, frame, seat_data, contact_data, actual["declared_count"],
                spec.contact_panel, panel_export, request.project, request.revision, spec.contact_passages,
                seat_key=seat, hardware=hardware, hardware_data=hardware_data, thread=spec.contact_thread)
            if hardware:
                report["unresolved"].append("仅核对指定构型紧固件与已测沉孔空间。另核螺纹、头型、长度、装配工具及承载")
            if result["work_seat"]["contact"].get("omitted_rim_count"):
                report["unresolved"].append("安装脚接触面另有圆孔未纳入四孔布局，逐一核实对面孔口、孔深和功能")
            if result["work_seat"]["contact"].get("open_path_count"):
                report["unresolved"].append("空孔从配合件内侧连通安装座背面，需独立核实介质边界、销件、堵头及密封")
            report["unresolved"].append("工位试装板仅复核已匹配的孔轴。另核定位、紧固、装拆、行程、强度及其他接口")
        report["unresolved"].append("按工位比较测试座重复圆孔，另核孔的实际用途、配合件、槽口、运动及安装空间")
    report["unresolved"].append("分别核对工艺模组和支撑件坐标。投影试片不代表承载底板，未核实运动、紧固和安装")
    if result["different_pitch"]:
        report["unresolved"].append("工艺模组与支撑件的阵列间距不同，不得互代，另核移动件、固定件及基准")


class CyclicService(Strict):
    operation_anchor: Label
    cycle_anchor: Label
    module_name: Label
    count_anchor: Label | None = None
    observation: ModuleObservation | None = None
    basis: Label
    trial_counts: list[Count] = Field(default_factory=list, max_length=16)
    cases: list[HandlingCase] = Field(min_length=1, max_length=32)
    shared_stage: SharedStage | None = None
    changeover: Changeover | None = None


class ProcessLine(Strict):
    project: Label
    revision: Label
    process: Label
    process_sha256: Digest
    pages: list[StrictInt] = Field(min_length=1, max_length=40)
    flow_diagram: FlowDiagram | None = None
    scenarios: list[ProcessScenario] = Field(default_factory=list, max_length=16)
    feed_window: FeedWindow | None = None
    service: CyclicService | None = None
    board: ModuleBoard | None = None


def _handoffs(routes, rows):
    tasks = {}
    edges = defaultdict(list)
    if len({r.name for r in routes}) != len(routes):
        raise ValueError("duplicate scenario")
    for route in routes:
        ids = {s.id: s.anchor for s in route.steps}
        if len(ids) != len(route.steps) or len(set(ids.values())) != len(ids):
            raise ValueError("each action needs a unique id and source anchor within its route")
        for step in route.steps:
            if step.anchor not in rows or len(set(step.after)) != len(step.after) or set(step.after) - ids.keys():
                raise ValueError("missing action text or invalid predecessor")
            task = tasks.setdefault(step.anchor, dict(anchor=step.anchor, action=rows[step.anchor], routes=[]))
            task["routes"].append(route.name)
            for previous in step.after:
                edges[ids[previous], step.anchor].append(route.name)
        TopologicalSorter({s.id: s.after for s in route.steps}).prepare()
    return tasks, [dict(before=a, after=b, routes=names) for (a, b), names in edges.items()]


def _equipment(tasks, rows, draft):
    # Only captions with a leader qualify. Keep duplicate captions on
    # different pages distinct, without treating either as a BOM occurrence.
    labels = {item["anchor"] for item in draft["linked_labels"]} if draft else set()
    matched = set()
    for task in tasks.values():
        action = task["action"]
        stem = action.removeprefix("下料入")
        names = {action, action + "机", action + "机构", action + "工位"}
        if stem:
            names.add(stem)
        candidates = sorted(a for a in labels if a not in tasks and rows[a] in names)
        task.update(equipment_candidates=candidates, equipment_verified=False)
        matched.update(candidates)
    return sorted(labels - matched)


def _ceil(n, d):
    return (n + d - 1) // d


def _capacity(service, rows, tasks, observation=None):
    if service.operation_anchor not in tasks:
        raise ValueError("bind service to a routed operation")
    seconds = line_cycle_seconds(rows.get(service.cycle_anchor, ""))
    if not seconds or seconds * 1000 != int(seconds * 1000):
        raise ValueError("require explicit positive line cycle limit in whole milliseconds")
    pitch = int(seconds * 1000)
    declared = None
    if service.count_anchor:
        if service.count_anchor in tasks:
            raise ValueError("module count must be separate from operation text")
        caption = rows.get(service.count_anchor, "")
        match = re.fullmatch(r"([1-9][0-9]{0,2})\s*(?:组|台|套)\s*(.+)", caption)
        if not match or match[2] != service.module_name or int(match[1]) > 128:
            raise ValueError("expected exact quantity and module name in a single caption")
        declared = int(match[1])
    if len({c.name for c in service.cases}) != len(service.cases):
        raise ValueError("duplicate timing case")
    if any(not c.load_ms or not c.unload_ms for c in service.cases):
        raise ValueError("each cyclic visit must unload then load")
    # The outgoing and incoming products may differ. Use independent upper
    # bounds even when the slowest phases occur on different routes.
    phases = {k: max(getattr(c, k) for c in service.cases)
              for k in ("unload_ms", "load_ms", "return_ms", "autonomous_ms")}
    exchange = phases["unload_ms"] + phases["load_ms"]
    shared = exchange + phases["return_ms"]
    occupied = exchange + phases["autonomous_ms"]
    independent = minimum = _ceil(occupied, pitch) if shared <= pitch else None
    stage = service.shared_stage
    if stage:
        if any(stage.offset_ms+stage.busy_ms > c.autonomous_ms for c in service.cases):
            raise ValueError("shared stage must fit inside every autonomous phase")
        # Fixed channel sharing can fail again at a larger number of nests.
        # Keep the independent handler/nest lower bound for diagnosis.
        if minimum is not None:
            minimum = next((n for n in range(minimum, 129) if channel_floor(stage, n) <= pitch), None)
    counts = set(service.trial_counts)
    if observation:
        counts.add(observation["active"])
    if stage and independent and independent <= 128:
        counts.add(independent)
    if declared:
        counts.add(declared)
        if declared > 1:
            counts.add(declared - 1)
    if minimum and minimum <= 128:
        counts.add(minimum)
    trials = []
    for n in sorted(counts):
        # At t=0 unload nest 1. Its next unload begins at n*pitch.
        earliest = max(shared, _ceil(occupied, n))
        details = {}
        conflicts = [key for key, fail in (("handler", shared > pitch), ("nest", occupied > n*pitch)) if fail]
        if stage:
            channel = details["channel"] = channel_plan(stage, n, pitch, exchange)
            earliest = max(earliest, channel["pitch_required_ms"])
            if not channel["within_limit"]:
                conflicts.append("shared_channel")
        if service.changeover and earliest <= pitch:
            details["lot"] = lot_plan(service.changeover, n, pitch, exchange, stage)
        trials.append(dict(active=n, pitch_required_ms=earliest, within_limit=earliest <= pitch,
                           next_unload_ms=n * pitch, autonomous_limit_ms=n * pitch - exchange,
                           nest_slack_ms=n * pitch - occupied, conflicts=conflicts, **details))
    return dict(assumptions=service.model_dump(mode="json"), routes=tasks[service.operation_anchor]["routes"],
                phase_bounds_ms=phases, pitch_limit_ms=pitch, declared_count=declared,
                load_complete_ms=exchange, handler_free_ms=shared, handler_slack_ms=pitch - shared,
                process_complete_ms=occupied, min_active_for_bounds=minimum, trials=trials,
                parallelism_verified=False, timing_verified=False,
                **(dict(independent_min_active=independent, channel_search_max_active=128) if stage else {}))


def plan_process_line(request, rows, draft, *, snapshot=None):
    routes, pending, pins = process_routes(request, draft, f"process={request.process_sha256}")
    tasks, edges = _handoffs(routes, rows)
    unassigned = _equipment(tasks, rows, draft)
    if not tasks:
        pending.append("选择流程图页或逐项指定场景，不按段落顺序推断工序")
    feed = _feed_window(rows, request.feed_window) if request.feed_window else None
    if feed:
        pending.extend(feed["unresolved"])
    service = request.service
    if service and request.feed_window and service.cycle_anchor != request.feed_window.cycle_anchor:
        raise ValueError("service and feed window must use the same line cycle source")
    observation = None
    if service and service.observation:
        if snapshot is None:
            raise ValueError("assembly observation requires a verified snapshot")
        observation = observed_modules(service.observation, snapshot)
    capacity = _capacity(service, rows, tasks, observation) if service else None
    if observation:
        declared = capacity["declared_count"]
        actual = observation["active"]
        trial = next(t for t in capacity["trials"] if t["active"] == actual)
        capacity["observation"] = dict(observation, declared_count=declared,
                                       matches_declared=None if declared is None else declared == actual,
                                       pitch_required_ms=trial["pitch_required_ms"], conflicts=trial["conflicts"])
        if declared is not None and declared != actual:
            pending.append(f"工艺标注 {declared} 组，快照选定范围启用 {actual} 组，核对版本、工位定义和并行方式")
        pending.append("快照只统计指定父级与配置中的直接实例，未证明工艺时长、可用通道或同时服务能力")
    if request.board and request.board.channel_network:
        network = request.board.channel_network
        if not service or not service.shared_stage or any(max(row) > service.shared_stage.channels for row in network.allowed):
            raise ValueError("bind physical connections to available channels in service.shared_stage")
        capacity["excludes_channel_network"] = True
        if network.rewire:
            if any(max(row) > service.shared_stage.channels for row in network.rewire.reachable):
                raise ValueError("reachable channel outside the shared stage")
            pending.append("改接仅供比较，复核物理可达性、隔离和切换损耗后另行提交新连接矩阵复算")
        pending.append("service 仅为不限接线的初筛，按最终横移站序核对通道周期表、隔离、切换时间、管线及复位")
    if capacity and request.board and (request.board.traverse or request.board.drive):
        capacity["excludes_traverse"] = True
        pending.append("service 只筛查不含横移与稳定的时间下界，整拍与行程另查 board.traverse 或 drive.trials 各排布候选")
    if capacity:
        pending.append("确认每拍一件、各模块可独立同时工作、返回行程可与加工重叠及各分支最坏用时")
        if service.shared_stage:
            pending.append("核对独立通道数量、固定启动窗口、阀路切换及复位，换站序后按实际访问顺序重新分配通道")
        if service.changeover:
            pending.append("批次按空机起步和整拍排空，核实停机、工位并行换型条件和首件验证，另核实整机运动时间")
    pending.append("结合产品三维核对动作、交接基准、互锁、可达性和换型，工序数量不能代替零件数量")
    return dict(project=request.project, revision=request.revision, sources=pins, paragraphs=rows,
                cycle_candidates=[dict(anchor=a, seconds=float(t)) for a, v in rows.items()
                                  if (t := line_cycle_seconds(v))],
                flow_diagram=draft, scenarios=[r.model_dump(mode="json") for r in routes],
                unassigned_labels=unassigned, operations=list(tasks.values()), handoffs=edges, feed_window=feed, service=capacity,
                unresolved=pending, status="hold", process_order_verified=False, production_release=False,
                native_executed=False)

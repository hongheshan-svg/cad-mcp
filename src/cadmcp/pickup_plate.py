"""Screen paired pickup footprints on independently registered product variants."""
import math

from pydantic import Field, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.step_sections import _compare_solid
from .learn.tripod import Coordinate, Distance, _backed, _radius, _top
from .opposed_ports import ThreadedCup, catalog_review, port_check
from .standards import tap_drill
from .pickup_load import (PickupCapacity, PickupDuty, check_inputs, compare, protect_margins,
                          resolve_payloads, screen)
from .pickup_search import PickupSearch
from .rules import check_part, summarize


class PickupPattern(Strict):
    pitch_mm: Distance
    shift_x_mm: Coordinate = Field(description="双孔中点相对安装板中心的 X 偏移")


class PickupEnvelope(Strict):
    name: Label
    basis: Label
    capacity: PickupCapacity | None = None
    max_lip_mm: Distance = Field(description="包含变形的最大接触外径")
    stem_min_mm: Distance
    stem_max_mm: Distance
    bore_mm: Distance
    bore_deviation_mm: Distance
    tool_radius_mm: Distance = Field(description="相对杆轴需保留的平面半径，含接头、螺母及装拆工具")

    @model_validator(mode="after")
    def sizes(self):
        if self.stem_min_mm > self.stem_max_mm or self.tool_radius_mm*2 < self.stem_max_mm:
            raise ValueError("check stem limits and installation envelope")
        return self


class PickupKey(Strict):
    xy_mm: tuple[Coordinate, Coordinate]
    pin_max_mm: Distance
    bore_mm: Distance
    deviation_mm: Distance
    error_mm: Distance = Field(description="装配后的销孔相对中心误差上界，含安装游隙和孔位误差")


class PickupPlate(Strict):
    basis: Label
    part_no: Label
    material: Label
    center_xy_mm: tuple[Coordinate, Coordinate]
    length_mm: Distance
    width_mm: Distance
    thickness_mm: Distance
    mount_pitch_mm: Distance
    mount_bore_mm: Distance
    mount_radius_mm: Distance = Field(description="安装孔周围的头部和工具保留半径，包含位置误差")
    min_web_mm: Distance
    min_radial_fit_mm: Distance | None = None
    position_error_mm: Distance = Field(description="工件、孔位、姿态、轮廓及运动误差的合计径向上界，不含杆在孔内游隙")
    edge_reserve_mm: Distance
    backing_depth_mm: Distance
    key: PickupKey | None = None
    duty: PickupDuty | None = None
    options: list[PickupEnvelope | ThreadedCup] = Field(min_length=1, max_length=8,
                                         description="按综合成本、易制造、易安装排序的几何候选，非选型批准")
    patterns: list[PickupPattern] = Field(default_factory=list, max_length=24)
    search: PickupSearch | None = None

    @model_validator(mode="after")
    def distinct(self):
        if self.duty and self.duty.closure:
            if self.search or self.duty.preserve:
                raise ValueError("separate closure diagnostics from pickup selection")
        elif self.search:
            from .pickup_search import patterns
            patterns(self)
        elif not self.patterns:
            raise ValueError("provide pickup patterns or a search grid")
        if len({o.name.casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate pickup option")
        direct = [o for o in self.options if isinstance(o, ThreadedCup)]
        if direct and not self.duty:
            raise ValueError("threaded catalog options require the pickup duty")
        if len(direct) != len(self.options) and self.min_radial_fit_mm is None:
            raise ValueError("a sliding stem requires min_radial_fit_mm")
        if direct and len(direct) != len(self.options) and self.duty.preserve:
            raise ValueError("compare stem fit and opposed ports in separate reference studies")
        if len({(o.pitch_mm, o.shift_x_mm) for o in self.patterns}) != len(self.patterns):
            raise ValueError("duplicate pickup pattern")
        if self.mount_radius_mm*2 < self.mount_bore_mm:
            raise ValueError("mounting keepout smaller than hole")
        return self


def _centers(pitch, shift=0.):
    return [shift-pitch/2, shift+pitch/2]


def _plate_margin(t, o, xs, play):
    # Hole webs and space for tools are distinct checks. Reserve the complete
    # circular envelopes on the plate for simultaneous access from above.
    screw = max(t.mount_bore_mm/2+t.min_web_mm, t.mount_radius_mm)
    stem = max((o.bore_mm+o.bore_deviation_mm)/2+t.min_web_mm,
               o.tool_radius_mm+play, o.max_lip_mm/2+play)+t.position_error_mm
    intervals = [(x, screw) for x in _centers(t.mount_pitch_mm)]+[(x, stem) for x in xs]
    margins = [min(t.length_mm/2-abs(x), t.width_mm/2)-r for x, r in intervals]
    margins.extend(abs(x-y)-r-s for j, (x, r) in enumerate(intervals) for y, s in intervals[:j])
    return min(margins)


def _key_check(t, o, xs, play):
    k = t.key
    x, y = k.xy_mm
    r = (k.bore_mm+k.deviation_mm)/2
    pin = k.pin_max_mm/2+k.error_mm
    fit = (k.bore_mm-k.deviation_mm)/2-pin
    screws = [(u, 0., t.mount_radius_mm) for u in _centers(t.mount_pitch_mm)]
    stems = [(u, 0., max(o.tool_radius_mm, o.max_lip_mm/2)+play+t.position_error_mm) for u in xs]
    # Require the entire misplaced pin disk to land on stock, well clear of
    # all openings. The same datum must constrain the mating plate separately.
    def margin(px, py, radius, keepouts):
        values = [t.length_mm/2-abs(px), t.width_mm/2-abs(py)]
        values += [math.hypot(px-u, py-v)-d for u, v, d in keepouts]
        return min(values)-radius

    web = margin(x, y, r+t.min_web_mm+k.error_mm, screws+stems)
    obstacles = screws+stems+[(x, y, r)]
    reverse = {name: margin(px, py, pin, obstacles) for name, px, py in
               [("half_turn", -x, -y), ("flip_y", -x, y), ("flip_x", x, -y)]}
    return dict(fit_margin_mm=fit, web_margin_mm=web, reverse_stock_mm=reverse,
                passes=min(fit, web, *reverse.values()) > 0, mating_pin_verified=False)


def _job(request, o, pattern, *, setting=None):
    t = request.pickup_plate
    threaded = isinstance(o, ThreadedCup)
    holes = (dict(name="AirPorts", type="tapped", size=o.ports.front.male_thread) if threaded else
             dict(name="Stems", type="simple", size="StemD",
                  diameter_tolerance=dict(lower=-o.bore_deviation_mm, upper=o.bore_deviation_mm)))
    part = PartSpec(name="PickupPlate", title="双吸盘安装试板", part_no=t.part_no, material=t.material,
                    surface_treatment="试算待核",
                    parameters=dict(Length=t.length_mm, Width=t.width_mm, Thick=t.thickness_mm,
                                    MountPitch=t.mount_pitch_mm, MountD=t.mount_bore_mm,
                                    Span=pattern.pitch_mm, ShiftX=pattern.shift_x_mm,
                                    **({} if threaded else {"StemD": o.bore_mm})),
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="rect", width="Length", height="Width")),
                    features=[dict(feature="hole", face="top", **holes,
                                   depth="through", pattern=dict(kind="grid", origin=["ShiftX-Span/2", 0],
                                                                 nx=2, ny=1, dx="Span", dy=0)),
                              dict(feature="hole", name="Mount", face="top", type="simple", size="MountD",
                                   depth="through", pattern=dict(kind="grid", origin=["-MountPitch/2", 0],
                                                                 nx=2, ny=1, dx="MountPitch", dy=0))])
    if k := t.key:
        from .ir.part import Hole
        part.features.append(Hole(feature="hole", name="KeyPin", face="top", type="simple",
                                  size=k.bore_mm, positions=[k.xy_mm], depth="through",
                                  diameter_tolerance=dict(lower=-k.deviation_mm, upper=k.deviation_mm)))
    sheet = DrawingSpec(model=part.name, sheet="A3", part_left_reserve_mm=25,
                        scale=2 if t.length_mm <= 80 and t.width_mm <= 40 and t.thickness_mm <= 20 else "auto",
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI", Quantity="1"),
                        notes=["仅供数字试装，禁止加工及投产。",
                               "气孔两端旋入，密封和有效牙待核。" if threaded else "双杆孔按坐标定位，注意安装方向。",
                               "安装接口、孔位公差与锁紧待核。", "未验证真空保持及取放负载。",
                               *([f"试排自由伸出 {setting['projection_mm']} mm，板底起算。"] if setting else [])]).for_ai()
    resolved = resolve_part(part)
    plan = plan_part_drawing(sheet, resolved, frame_left_mm=25)
    return (dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()),
            summarize(check_part(resolved)+check_drawing(plan)))


def _expected(t, o, xs):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder

    shape = BRepPrimAPI_MakeBox(gp_Pnt(-t.length_mm/2, -t.width_mm/2, 0),
                                t.length_mm, t.width_mm, t.thickness_mm).Shape()
    diameter = tap_drill(o.ports.front.male_thread) if isinstance(o, ThreadedCup) else o.bore_mm
    holes = [(x, 0., diameter) for x in xs]
    holes.extend((x, 0., t.mount_bore_mm) for x in _centers(t.mount_pitch_mm))
    if t.key:
        holes.append((*t.key.xy_mm, t.key.bore_mm))
    for x, y, d in holes:
        tool = _cylinder([x, y, 0], [0, 0, 1], d/2, -1, t.thickness_mm+1)
        op = BRepAlgoAPI_Cut(shape, tool)
        if not op.IsDone() or op.Shape().IsNull():
            raise ValueError("invalid pickup plate")
        shape = op.Shape()
    return shape


def _locations(t, xs):
    # A half turn is its own inverse. Map the stationary tool back onto
    # the unmodified workpiece so the same face and backing cache apply.
    ox, oy = t.center_xy_mm
    for x in xs:
        point = (ox+x, oy)
        yield "direct", point, point
        if t.duty and t.duty.half_turn:
            yield "turned", point, t.duty.half_turn.opposite(*point)


def _trial_groups(request, bodies, tops, trials, estimates, *, cache=None):
    t = request.pickup_plate
    radii, backing = cache if cache is not None else ({}, {})
    common_face = t.duty and t.duty.contact_part
    for o in t.options:
        if isinstance(o, ThreadedCup):
            joint = port_check(o.ports, t.thickness_mm)
            if joint["issues"]:
                trials.append(dict(option=o.name, ports=joint, issue="opposed_ports"))
                continue
            play = o.ports.radial_error_mm
            mounting = dict(ports=joint, port_radial_error_mm=play)
        else:
            fit = (o.bore_mm-o.bore_deviation_mm-o.stem_max_mm)/2
            play = (o.bore_mm+o.bore_deviation_mm-o.stem_min_mm)/2
            if fit < t.min_radial_fit_mm:
                trials.append(dict(option=o.name, minimum_fit_mm=fit, issue="stem_fit"))
                continue
            mounting = dict(minimum_fit_mm=fit, maximum_play_mm=play)
        required = o.max_lip_mm/2+play+t.position_error_mm+t.edge_reserve_mm
        candidates = []
        for index, pattern in enumerate(t.patterns):
            xs = _centers(pattern.pitch_mm, pattern.shift_x_mm)
            clearance = _plate_margin(t, o, xs, play)
            row = dict(option=o.name, pattern=index, local_x_mm=xs, **mounting,
                       required_radius_mm=required, installation_margin_mm=clearance,
                       contacts=[])
            trials.append(row)
            if clearance < 0:
                row["issue"] = "installation"
                continue
            if t.key:
                row["key"] = _key_check(t, o, xs, play)
                if not row["key"]["passes"]:
                    row["issue"] = "key_orientation"
                    continue
            for i, ((faces, _, z), variant) in enumerate(zip(tops, request.variants, strict=True)):
                for orientation, point, source in _locations(t, xs):
                    key = (common_face or variant.name, source)
                    if key not in radii:
                        radii[key] = _radius(faces, *source)
                    margin = radii[key]-required
                    if margin >= 0 and (key, required) not in backing:
                        backing[key, required] = _backed(bodies[i], *source, z, required, t.backing_depth_mm)
                    row["contacts"].append(dict(name=variant.name, contact_part=key[0], point_mm=[*point, z],
                                                orientation=orientation, registered_point_mm=[*source, z],
                                                radius_mm=radii[key], margin_mm=margin,
                                                backed=backing.get((key, required))))
            row["minimum_margin_mm"] = min(c["margin_mm"] for c in row["contacts"])
            row["surface_lip_limit_mm"] = max(0., o.max_lip_mm+2*row["minimum_margin_mm"])
            if row["minimum_margin_mm"] < 0:
                row["issue"] = "edge_or_recess"
            elif not all(c["backed"] for c in row["contacts"]):
                row["issue"] = "insufficient_backing"
            else:
                if t.duty:
                    row["load"] = screen(t, o, xs, play, request.variants, tops, estimates)
                    if row["load"]["issues"]:
                        row["issue"] = "pickup_load"
                        continue
                candidates.append(row)
        yield o, candidates


def _contact_bodies(request, bodies, paths):
    from .learn.tripod import load_registered_parts

    duty = request.pickup_plate.duty
    if not duty or not duty.common_parts:
        return bodies, [], []
    solids, units = load_registered_parts(paths, duty.common_parts)
    if duty.contact_part is None:
        return bodies, solids, units
    contact = next(s for s, part in zip(solids, duty.common_parts, strict=True) if part.name == duty.contact_part)
    return [contact]*len(bodies), solids, units


def _carried(result, request, bodies, solids, units, estimates):
    from .learn.step_pair import _bounds, _common
    from .model_payload import combined, estimate

    duty = request.pickup_plate.duty
    parts = duty.common_parts
    extra = result["common_parts"] = {}
    conflicts = result["carried_conflicts"] = []
    if duty.contact_part:
        for v, body, z in zip(request.variants, bodies, result["top_z_mm"], strict=True):
            if _bounds(body)[1][2] >= z:
                conflicts.append(dict(part=v.name, issue="reaches_contact_plane"))
    for i, (part, solid) in enumerate(zip(parts, solids, strict=True)):
        extra[part.name] = dict(estimate(part.payload, part, solid), units=units[i])
        if "issue" in extra[part.name]:
            return None
        if part.name != duty.contact_part and _bounds(solid)[1][2] >= min(result["top_z_mm"]):
            conflicts.append(dict(part=part.name, issue="reaches_contact_plane"))
        for other, body in zip([*request.variants, *parts[:i]], [*bodies, *solids[:i]], strict=True):
            volume = _common(solid, body)
            if volume > 0:
                conflicts.append(dict(part=part.name, other=other.name, issue="overlap", volume_mm3=volume))
    result["combined_payloads"] = {name: combined(main, extra.values()) for name, main in estimates.items()}
    return result["combined_payloads"]


def _native_probes(request, trials):
    from .face_probe import plan_probe
    from .model_payload import NativePayload

    duty = request.pickup_plate.duty
    sources = ([(part, part.payload) for part in duty.common_parts if part.name == duty.contact_part]
               if duty.contact_part else [(v, duty.payloads[v.name]) for v in request.variants])
    probes = {}
    for variant, payload in sources:
        if isinstance(payload, NativePayload):
            samples = (c for row in trials for c in row.get("contacts", []) if c["contact_part"] == variant.name)
            if probe := plan_probe(variant, payload, samples):
                probes[variant.name] = probe.model_dump(mode="json")
    return probes


def plan_pickup(report, request, bodies, exports, common_paths=()):
    from .learn.step_scene import _StepSources

    t = request.pickup_plate
    check_inputs(t, request.variants)
    surfaces, solids, units = _contact_bodies(request, bodies, common_paths)
    tops = ([_top(surfaces[0])]*len(bodies) if t.duty and t.duty.contact_part
            else [_top(body) for body in surfaces])
    heights = [top[2] for top in tops]
    trials = []
    result = report["pickup"] = dict(scope="full_discs_on_single_top_faces", top_z_mm=heights,
                                    trials=trials, selected=None, lifting_verified=False,
                                    purchase_authorized=False, motion_authorized=False)
    if max(heights)-min(heights) > 1e-6 and not (t.search and t.search.travel):
        report["pending"].append("各款初触高度不同，须核实补偿行程和装配基准")
        return report
    eligible = {}
    estimates = resolve_payloads(t.duty, request.variants, bodies) if t.duty else {}
    if estimates:
        result["model_payloads"] = estimates
        if any("issue" in data for data in estimates.values()):
            report["pending"].append("原生质量数据与 STEP 几何不符，核对构型、坐标和导出精度")
            return report
        report["pending"].append("均质模型质量仅供试算，核实实物材料、附载、重心及质量上限")
        if t.duty.common_parts:
            estimates = _carried(result, request, bodies, solids, units, estimates)
            if estimates is None:
                report["pending"].append("随行件原生数据与 STEP 不符，复核构型、坐标和导出精度")
                return report
            report["pending"].append("逐款计入随行件，需确认工序状态、连接和实际随行关系")
            if result["carried_conflicts"]:
                report["pending"].append("工件重叠或其他零件到达吸取平面，仅列假设载荷，暂停出图")
    if t.duty and t.duty.closure:
        if request.built_pickup_plate:
            raise ValueError("check the built plate separately from closure diagnostics")
        from .pickup_closure import diagnose_closure
        result["closure"] = diagnose_closure(request, report, bodies, solids[0])
        report["pending"].append("仅比较登记位置与刚体首触。须确认实际合件状态、变形及吸盘行程，不得据此设定设备")
        return report
    if t.search:
        from .pickup_search import search_plate
        return search_plate(report, request, surfaces, tops, estimates, exports)
    groups = _trial_groups(request, surfaces, tops, trials, estimates)
    if t.duty:
        groups = list(groups)
        result["native_probes"] = _native_probes(request, trials)
        catalog = {o.name: catalog_review(o, t.duty, trials) for o in t.options if isinstance(o, ThreadedCup)}
        if catalog:
            result["catalog"] = catalog
            report["pending"].append("目录理论吸力不作联合额定值，核实工作真空、表面、有效牙、密封和联合承载报告")
    if result.get("carried_conflicts"):
        # Keep the load diagnostics even when the assembled state is unresolved.
        for _, candidates in groups:
            for row in candidates:
                row.setdefault("issue", "carried_geometry")
        return report
    if t.duty and t.duty.preserve:
        result["preservation"] = protect_margins(trials, t.duty.preserve)
        if result["preservation"]["status"] != "compared":
            report["pending"].append("原孔组在当前工况下的几何不成立，核实对照方案")
            return report
    for o, candidates in groups:
        for row in sorted(candidates, key=lambda r: (r.get("load", {}).get("maximum_use", 0),
                                                     -r["minimum_margin_mm"], -r["installation_margin_mm"])):
            if "issue" in row:
                continue
            pattern = t.patterns[row["pattern"]]
            job, rules = _job(request, o, pattern)
            row["rules"] = rules
            if not rules["passed"] or rules["warnings"]:
                row["issue"] = "drawing_or_part_rules"
                continue
            eligible[o.name] = (o, row, job)
            break
        if eligible and not t.duty:
            break
    if not eligible:
        report["pending"].append("无共用双吸盘布置，核实接触面、孔组、安装空间及所需载荷证据")
        return report
    choice = next(iter(eligible))
    if t.duty:
        ranking = result["selection"] = compare(o for o, _, _ in eligible.values())
        if len(eligible) > 1 and len(ranking["preferred"]) != 1:
            report["pending"].append("候选并列或比较依据不完整，核实风险、总成本、制造与安装难度")
            return report
        if ranking["preferred"]:
            choice = ranking["preferred"][0]
        else:
            report["pending"].append("仅一个候选通过试算，成本或制造安装依据缺失，不能定型")
        report["pending"].append("仅为固定姿态平移试算，核实重心、急停、联合承载及失压防坠，不允许据此起吊")
    o, row, job = eligible[choice]
    result["selected"] = dict(option=o.name, pattern=row["pattern"], centers_x_mm=row["local_x_mm"])
    if t.patterns[row["pattern"]].shift_x_mm:
        result["reversed_margin_mm"] = min(_radius(faces, *source)-row["required_radius_mm"]
                                           for faces, _, _ in tops
                                           for _, _, source in _locations(t, [-x for x in row["local_x_mm"]]))
        report["pending"].append("孔组偏置，须核实配套防反销、安装方向与反装后的落点")
    if request.built_pickup_plate:
        solid = _StepSources()[exports["built_pickup_plate"], request.built_pickup_plate.sha256]
        check = result["export_check"] = _compare_solid(_expected(t, o, row["local_x_mm"]), solid)
        if not check["matched"]:
            report["pending"].append("吸盘试板导出件不一致，复核偏移方向和孔位")
            return report
    report.update(status="hold", jobs=[job])
    report["pending"].append("仅供试画，另核吸盘规格、压缩、保持、载荷力矩、防坠与动态试验")
    return report

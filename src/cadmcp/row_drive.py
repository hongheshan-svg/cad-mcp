"""Horizontal indexing axis and a separate, crossed two-pair mounting plate trial."""
from functools import partial
import math
from typing import Literal

from pydantic import Field, StrictInt, model_validator

from . import materials
from .axis_trial import AxisTrial
from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .row_holding import GripRating
from .row_lift import LiftRating, drop_window, screen_lift
from .row_moment import AxisMoments, MomentStudy, screen_moments
from .row_payload import RowPayload, row_payload, with_adapter
from .row_transfer import TransferStudy
from .row_traverse import HandlerReserve, RowTraverse, VisitOrder, add_rewire_review, screen_traverse, select_route
from .rules import check_part, summarize
from .selection import SelectionCheck, SelectionReview, compare_selection
from .slot_layout import Allowance


class AxisFace(Strict):
    file: Label
    sha256: Digest
    outward: Literal["+x", "-x", "+y", "-y", "+z", "-z"]


class AxisRating(Strict):
    """Simultaneous working profile and derated net capacities at the carriage."""
    carriage: AxisFace
    lift: LiftRating | None = None
    gripper: GripRating | None = None
    moments: AxisMoments | None = None
    speed_mm_s: float = Field(strict=True, gt=0, le=1e6, allow_inf_nan=False)
    acceleration_mm_s2: float = Field(strict=True, gt=0, le=1e7, allow_inf_nan=False)
    usable_stroke_mm: Distance
    settle_ms: StrictInt = Field(ge=0, le=86_400_000)
    payload_kg: Distance
    peak_n: Distance
    peak_duration_ms: StrictInt = Field(gt=0, le=86_400_000)
    continuous_n: Distance
    position_error_mm: Allowance

    @model_validator(mode="after")
    def net_limits(self):
        if self.peak_n < self.continuous_n:
            raise ValueError("peak thrust below continuous thrust")
        return self


class AdapterExport(Strict):
    model: Label
    file: Label
    sha256: Digest


class AxisAdapter(Strict):
    part_no: Label
    material: Label
    surface_treatment: Label | None = None
    tool: AxisFace
    thickness_mm: Distance
    stock_increment_mm: Distance
    passage_mm: Distance
    access_radius_mm: Distance
    minimum_land_mm: Distance
    max_length_mm: Distance
    max_width_mm: Distance
    built: AdapterExport | None = None


class AxisStudy(Strict):
    basis: Label
    order: VisitOrder
    handler_reserve_ms: HandlerReserve = 0
    end_allowance_mm: Allowance
    payload_kg: Distance | None = Field(None, description="不含接板的总外载上界。和实体估算同时提供时取大")
    payload_from_steps: RowPayload | None = None
    moments: MomentStudy | None = None
    transfer: TransferStudy | None = None
    resistance_n: Allowance = Field(description="运动、保持及反向时附加轴向阻力绝对值上界")
    force_factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False)
    position_budget_mm: Distance
    other_error_mm: Allowance
    adapter: AxisAdapter
    ratings: dict[Label, AxisRating] = Field(min_length=1, max_length=16)
    review: SelectionReview
    trial: AxisTrial | None = None

    @model_validator(mode="after")
    def common_basis(self):
        if self.payload_kg is None and self.payload_from_steps is None:
            raise ValueError("supply a total payload or bound STEP mass inputs")
        if self.transfer:
            if not self.moments or len(self.moments.alternate_datums_mm) > 8:
                raise ValueError("transfer requires a moment study with at most eight alternatives")
            if self.transfer.jaws and self.payload_from_steps and not self.payload_from_steps.additional_upper_kg:
                raise ValueError("include gripper hardware in the moving mass budget")
        holding = self.transfer and self.transfer.jaws and self.transfer.jaws.holding
        if any(bool(r.gripper) != bool(holding) for r in self.ratings.values()):
            raise ValueError("supply holding study and effective gripper rating for every candidate together")
        if self.moments and not self.payload_from_steps:
            raise ValueError("axis moments require registered STEP masses")
        lift = self.transfer and self.transfer.lift
        if any(bool(r.lift) != bool(lift) for r in self.ratings.values()):
            raise ValueError("supply lift study and lift ratings together for every candidate")
        if lift:
            if not holding or lift.moving_hardware_kg > self.payload_from_steps.additional_upper_kg:
                raise ValueError("lift requires holding checks and a sufficient additional mass budget")
            series = self.transfer.jaws.extensions
            if series and series.pair_mass_budget_kg > lift.moving_hardware_kg:
                raise ValueError("pad budget exceeds lift hardware mass")
        if holding:
            products = self.payload_from_steps.products
            if any(k not in products or v.sha256 != products[k].sha256 for k, v in holding.products.items()):
                raise ValueError("holding interfaces do not match payload revisions")
        if any(bool(r.moments) != bool(self.moments) for r in self.ratings.values()):
            raise ValueError("supply the moment study and moment ratings for every axis together")
        if self.trial and self.trial.capture and not self.adapter.built:
            raise ValueError("assembly readback requires the selected adapter export")
        if self.review.tap_sources or "axis_screen" in {s.casefold() for s in self.review.safety_checks}:
            raise ValueError("use separate native screw checks and reserve axis_screen for calculations")
        if set(self.ratings) != {v.model for v in self.review.options}:
            raise ValueError("supply one rating per reviewed model")
        if self.adapter.access_radius_mm < self.adapter.passage_mm/2:
            raise ValueError("access envelope smaller than passage")
        return self


def _adapter(req, carriage, tool):
    from .module_board import _up
    from .slot_layout import _d

    # Orient the tool pair along X and carriage pair along Y. Both use their
    # own pilot midpoint as datum, even for asymmetric STEP envelopes.
    x, y = (v["pair_pitch_mm"] for v in (tool, carriage))
    tx, ty = tool["symmetric_span_mm"][::-1]
    cx, cy = carriage["symmetric_span_mm"]
    r, access, land = req.passage_mm/2, req.access_radius_mm, req.minimum_land_mm
    gaps = [(x-cx)/2-access, (y-ty)/2-access]
    web = min(x, y, math.hypot(x/2, y/2))-2*r
    size = [float(_up(_d(max(a, b, pitch+2*(access+land))), _d(req.stock_increment_mm)))
            for a, b, pitch in ((tx, cx, x), (ty, cy, y))]
    issues = []
    if max(d for end in (tool, carriage) for d in end["face"]["diameters_mm"]) >= req.passage_mm:
        issues.append("pilot_diameter")
    if min(gaps) < land:
        issues.append("driver_access")
    if web < land or math.hypot(x/2, y/2) < 2*access+land:
        issues.append("adapter_web")
    if size[0] > req.max_length_mm or size[1] > req.max_width_mm:
        issues.append("adapter_size")
    mass = math.prod(size)*req.thickness_mm*materials.model_density(req.material, None)*1e-9
    return dict(issues=issues, size_mm=size, tool_pitch_mm=x, carriage_pitch_mm=y,
                access_gaps_mm=gaps, web_mm=web, blank_mass_kg=mass,
                centers_mm=[[-x/2, 0], [x/2, 0], [0, -y/2], [0, y/2]])


def _job(request, plate):
    a = request.board.drive.adapter
    part = PartSpec(name="AxisAdapter", title="横移轴工具接板", part_no=a.part_no, material=a.material,
                    surface_treatment=a.surface_treatment,
                    parameters=dict(Length=plate["size_mm"][0], Width=plate["size_mm"][1], Thick=a.thickness_mm,
                                    ToolPitch=plate["tool_pitch_mm"], SlidePitch=plate["carriage_pitch_mm"],
                                    Bore=a.passage_mm),
                    base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Length", height="Width")),
                    features=[dict(feature="hole", name="Passages", type="simple", face="top", size="Bore",
                                   positions=[["-ToolPitch/2", 0], ["ToolPitch/2", 0],
                                              [0, "-SlidePitch/2"], [0, "SlidePitch/2"]])])
    scale = 2 if max(*plate["size_mm"], a.thickness_mm*3) <= 60 else "auto"
    sheet = DrawingSpec(model=part.name, name="AxisAdapter_Holes", sheet="A3", scale=scale, hole_table=True,
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI",
                                         Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=["横向孔对接工具，纵向孔对接滑台。", "载荷及紧固待核，禁止投产。"]).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(check_part(resolve_part(part)))


def _load(req, rating, peak, timing, limit):
    # Use a per-pitch upper bound on RMS. Resistance can oppose either
    # acceleration or braking, and can persist for the entire dwell.
    accel = rating.acceleration_mm_s2
    holding = req.resistance_n*req.force_factor
    for route in timing["alternatives"]:
        ramp = min(rating.speed_mm_s/accel, math.sqrt(route["max_move_mm"]/accel))
        share = min(1., 2000*ramp/limit)
        rms = math.sqrt(share*peak**2+(1-share)*holding**2)
        route.update(ramp_ms=1000*ramp, rms_bound_n=rms)
        if "lift" in timing:
            route["issues"].extend(timing["lift"]["issues"])
        if "transfer" in timing:
            route["issues"].extend(timing["transfer"]["issues"])
        if "moments" in timing:
            route["issues"].extend(timing["moments"]["issues"])
        if peak > rating.peak_n:
            route["issues"].append("axis_peak")
        if peak > rating.continuous_n and 1000*ramp > rating.peak_duration_ms:
            route["issues"].append("peak_duration")
        if rms > rating.continuous_n:
            route["issues"].append("axis_rms")
    select_route(timing)


def choose_drive(request, report, layouts, *, geometry=None, bodies=None):
    """Rank each drive once across all geometrically feasible row orientations."""
    req = request.board.drive
    faces = report["drive_interfaces"]
    adapter = req.adapter
    board = request.board
    numbers = [board.part_no]
    if board.stack:
        numbers.extend([board.stack.riser_part_no, board.stack.assembly_part_no])
    if board.product_row:
        for item in (board.product_row.rest, board.product_row.probe):
            if item:
                numbers.append(item.part_no)
    if adapter.part_no.casefold() in {n.casefold() for n in numbers}:
        raise ValueError("drive adapter needs a separate part number")
    series = req.transfer and req.transfer.jaws and req.transfer.jaws.extensions
    if series:
        if req.trial:
            numbers.extend([req.trial.carriage_part_no, req.trial.tool_part_no, req.trial.assembly_part_no])
        if series.part_no.casefold() in {n.casefold() for n in [*numbers, adapter.part_no]}:
            raise ValueError("grip pad requires its own part number")
        if series.candidate not in req.ratings or series.direction not in {direction for direction, _, _ in layouts}:
            raise ValueError("pad search requires a named candidate and feasible board direction")
        if series.pair_mass_budget_kg > req.payload_from_steps.additional_upper_kg:
            raise ValueError("pad budget exceeds additional moving mass")
    service = report["service"]
    review = req.review.model_copy(deep=True)
    review.safety_checks.append("axis_screen")
    trials = {}
    result = report["drive"] = dict(issues=[], trials=trials, production_release=False,
                                    purchase_authorized=False, status="hold", selection_basis="axis_then_board_area")
    if bank := request.board.receiver_bank:
        pitch = service["pitch_limit_ms"]
        service = dict(service, pitch_limit_ms=bank.index_limit(pitch))
        result["cell_budget"] = dict(input_ms=pitch, cells=bank.cells, cell_period_ms=bank.cells*pitch,
                                     reserve_ms=bank.reserve_ms, receiver_ms=bank.receiver_budget_ms,
                                     index_limit_ms=service["pitch_limit_ms"])
        report["unresolved"].append("横移初选按各独立单元的预分配时间，须用并排试装逐站复算承接、越站及制停占地")
    if req.payload_from_steps:
        result["payload"] = row_payload(req, report)
        report["unresolved"].append("按单件随行估重，复核密度上界、成品质量、夹具与线缆范围、偏载及同时持件数量")
    report["unresolved"].append("横移轴及交叉孔接板初筛，另核实际负载曲线、力矩、寿命、精度、安装公差、紧固及跨站路径")
    if req.transfer:
        if geometry is None or not bodies:
            raise ValueError("missing registered transfer geometry")
        if req.transfer.jaws and req.transfer.jaws.holding:
            if req.transfer.jaws.holding.products.keys() != {v.name for v in board.product_row.variants}:
                raise ValueError("holding interfaces must cover exactly the gripped variants")
            report["unresolved"].append("对称均载摩擦初筛，指垫受力分布、失压保持实测、失效保护和局部压伤待核")
        result["transfer_inputs"] = req.transfer.model_dump(mode="json")
        result["transfer_units"] = geometry.units
        if req.transfer.lift:
            if board.product_row.rest:
                report["unresolved"].append("下位按三点承托和相邻工位占用复核，整架视作禁入区。仅空爪张开横移，另核上位交接及支承强度")
            else:
                report["unresolved"].append("未提供承托，不能确认下位能放件，另核上下交接支承")
            report["unresolved"].append("按候选动作时间复算分轴取放节拍。另核机构本体、线缆、制停距离和实测失能保护")
        else:
            report["unresolved"].append("仅复核所给障碍和等高横移，另查取放升降、夹紧力、附件连接、线缆、实装和异常工况")
    if req.moments:
        result["moment_inputs"] = req.moments.model_dump(mode="json")
        report["unresolved"].append("仅按分轴平移及三轴力矩比绝对值之和初筛，另核目录组合条件、夹持姿态、冲击及急停")
    for option in review.options:
        name = option.model
        rating = req.ratings[name]
        plate = _adapter(adapter, faces["carriages"][name], faces["tool"])
        mass = (with_adapter(req, result["payload"], plate) if req.payload_from_steps
                else req.payload_kg+plate["blank_mass_kg"])
        peak = (req.resistance_n+mass*rating.acceleration_mm_s2/1000)*req.force_factor
        issues = list(plate["issues"])
        duty = service
        if rating.lift:
            lift, duty = screen_lift(req, rating, result["payload"], mass, service)
            issues.extend(lift["issues"])
        error = rating.position_error_mm+req.other_error_mm
        if error > req.position_budget_mm:
            issues.append("axis_position")
        if mass > rating.payload_kg:
            issues.append("axis_payload")
        profile = RowTraverse(basis=req.basis, order=req.order, end_allowance_mm=req.end_allowance_mm,
                              handler_reserve_ms=req.handler_reserve_ms,
                              **rating.model_dump(include={"speed_mm_s", "acceleration_mm_s2", "settle_ms", "usable_stroke_mm"}))
        routes = {}
        for key, pitch, count in layouts:
            timing = routes[key] = screen_traverse(profile, pitch, count, duty, board.channel_network, defer_rewire=True)
            if rating.lift:
                timing["lift"] = lift
            check_transfer = None
            if req.transfer:
                check_transfer = partial(geometry.evaluate, board, report, bodies, plate, name, key,
                                         timing["center_span_mm"], count=count)
                timing["transfer"] = check_transfer(req.moments.product_datum_mm)
                if handoff := timing["transfer"].get("handoff"):
                    for route in timing["alternatives"]:
                        route["drop_window"] = drop_window(req.transfer.lift, rating, service, route, handoff)
            if req.moments:
                timing["moments"] = screen_moments(board, report, plate, rating, key, check_transfer)
            _load(req, rating, peak, timing, service["pitch_limit_ms"])
            add_rewire_review(timing, board.channel_network, duty)
        if all(t["issues"] for t in routes.values()):
            issues.append("no_index_route")
        trials[name] = dict(issues=issues, adapter=plate, payload_bound_kg=mass,
                            payload_margin_kg=rating.payload_kg-mass, peak_bound_n=peak,
                            position_bound_mm=error, by_direction=routes)
        option.checks["axis_screen"] = SelectionCheck(status="fail" if issues else "pass",
                                                     evidence="see drive.trials for this model")
    if series:
        from .row_pad import screen_extensions

        trial = trials[series.candidate]
        option = next(o for o in req.review.options if o.model == series.candidate)
        blocked = [k for k in req.review.required if k not in option.checks or option.checks[k].status != "pass"]
        if blocked or set(trial["issues"])-{"no_index_route"}:
            result["pad_search"] = dict(status="hold", issues=trial["issues"], unresolved_checks=blocked,
                                        production_release=False)
        else:
            result["pad_search"] = screen_extensions(request, report, geometry, bodies, trial["adapter"],
                                                     trial["by_direction"][series.direction], series)
        report["unresolved"].append("加长试件未替换原件。另审夹具接口、刚度和质量包络，以新 STEP 重做完整选型")
    comparison = result["comparison"] = compare_selection(review)
    if comparison["status"] != "preferred_for_review":
        result["issues"].append(comparison["status"])
        return set()
    name, = comparison["preferred"]
    result["selected"] = name
    return {key for key, t in trials[name]["by_direction"].items() if not t["issues"]}


def _mount_check(plate, adapter, exported, mounts, interfaces, name):
    from .ir.assembly_resolve import apply
    from .learn.row_contact import _patch
    from .learn.step_pair import _mounted, placement

    checks = {}
    # Reconstruct both interfaces in plate coordinates. Put the common
    # contact plane at zero for the planar patch calculation only.
    for side, solid, source, axis, sign, centers in (
        ("tool", mounts[0], interfaces["tool"]["face"], "x", 1, plate["centers_mm"][:2]),
        ("carriage", mounts[1], interfaces["carriages"][name]["face"], "y", -1, plate["centers_mm"][2:]),
    ):
        z = adapter.thickness_mm if sign == 1 else 0.
        targets = [[x, y, z] for x, y in centers]
        frame = placement(dict(axis=axis, outward=[0, 0, sign], centers_mm=targets), source, 1)
        deviations = [math.dist(apply(frame, pt), target)
                      for pt, target in zip(source["centers_mm"], targets, strict=True)]
        shift = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, -z]]
        end = _mounted(_mounted(solid, frame), shift)
        base = _mounted(exported, shift)
        area, _ = _patch(base, end) if sign == 1 else _patch(end, base)
        checks[side] = dict(pose_mm=frame, axis_errors_mm=deviations, contact_area_mm2=area,
                            matched=max(deviations) <= 1e-6, contact_load_verified=False)
    return checks


def finish_drive(request, report, exported, mounts):
    from .module_board import _check_board

    result = report["drive"]
    name = result["selected"]
    chosen = result["trials"][name]
    plate = chosen["adapter"]
    a = request.board.drive.adapter
    for job in [*report["jobs"], report.get("probe", {}).get("seating", {}).get("job")]:
        if job and job["part"]["part_no"].casefold() == a.part_no.casefold():
            raise ValueError("duplicate adapter part number")
    direction = "fixed"
    if request.board.product_row:
        layout = report["product_row"]
        direction = layout["options"][layout["selected"]]["process_x_along"]
    timing = chosen["by_direction"][direction]
    result["direction"] = direction
    result["traverse"] = timing
    if timing["selected"] is None:
        result["issues"].append("no_index_route")
        return
    if a.built:
        if a.built.model != name:
            result["issues"].append("adapter_model")
            return
        result["export_check"] = _check_board(exported, *plate["size_mm"], a.thickness_mm,
                                              a.passage_mm, plate["centers_mm"])
        if not result["export_check"]["matched"]:
            result["issues"].append("adapter_export")
            return
        checks = result["mount_check"] = _mount_check(plate, a, exported, mounts, report["drive_interfaces"], name)
        if not all(c["matched"] for c in checks.values()):
            result["issues"].append("adapter_axes")
            return
    job, result["checks"] = _job(request, plate)
    if not result["checks"]["passed"]:
        result["issues"].append("adapter_rules")
        return
    result["job"] = job

"""Size two-ended risers from a measured interface and a working height."""
import math
from decimal import Decimal

from pydantic import Field

from .clearance_search import ClearanceSearch, search_clearance
from .counterbore_joint import CounterboreJoint, ScrewScreen, gauge_solid, plan_counterbore_joint
from .drawing_delivery import Digest, Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly import MountingSite
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .opposed_pilots import opposed_part, opposed_solid as _reference
from .rules import check_part, summarize
from .selection_order import screening_only
from .slot_layout import Allowance
from .socket_cap_fit import CapSample, check_cap
from .standards import ext_thread, tap_drill


class RiserFastening(Strict):
    """Explicit trial thread. A pilot on its own never identifies a thread."""
    basis: Label
    thread: Label
    thread_depth_mm: Distance
    pilot_depth_mm: Distance | None = None
    alternative_thicknesses_mm: list[Distance] = Field(default_factory=list, max_length=16)
    clearance_search: ClearanceSearch | None = None
    sample: CapSample | None = None
    required_sites: list[MountingSite] | None = Field(None, min_length=1, max_length=96,
        description="独立项目清单，勿从输出装配复制。按当前指定板厚及装配坐标逐项比对")
    min_edge_web_mm: Distance
    edge_loss_mm: Allowance
    screws: ScrewScreen


class GaugeCapture(Strict):
    native_sha256: Digest
    configuration: Label
    step: Label
    step_sha256: Digest


class StackCapture(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    board_native_sha256: Digest
    riser_native_sha256: Digest
    board_configuration: Label
    riser_configuration: Label
    riser_step: Label
    riser_step_sha256: Digest
    gauge: GaugeCapture | None = None
    rest: GaugeCapture | None = None


class RiserStack(Strict):
    basis: Label
    assembly_part_no: Label
    riser_part_no: Label
    material: Label
    surface_treatment: Label | None = None
    height_mm: Distance
    height_tolerance_mm: Distance
    plate_tolerance_mm: Distance
    riser_tolerance_mm: Distance
    max_riser_spread_mm: Distance
    tip_overrun_mm: Allowance
    min_tip_web_mm: Distance
    fastening: RiserFastening | None = None
    capture: StackCapture | None = None


def _identify(data, end):
    """A matching port alone cannot establish what is behind the end face."""
    from .learn.step_pair import _bounds, _cross, _mounted, _read
    from .learn.step_sections import _compare_solid

    source = _read(data)
    low, high = _bounds(source)
    face = end["face"]
    x = face["outward"]
    y = [int(a == face["axis"]) for a in "xyz"]
    z = _cross(x, y)
    n = next(i for i in range(3) if x[i])
    length = high[n]-low[n]
    thickness, width = end["symmetric_span_mm"]
    args = dict(width=width, thickness=thickness, pitch=end["pair_pitch_mm"],
                diameter=face["diameters_mm"][0], depth=end["straight_depths_mm"][0],
                angle=end["tip_angles_deg"][0])
    args = {k: round(v, 6) for k, v in args.items()}
    if (min(args.values()) <= 0 or args["angle"] >= 180 or
            length <= 2*max(end["total_depths_mm"])):
        raise ValueError("expected non-intersecting opposed drills")
    a, b = face["centers_mm"]
    frame = [[x[i], y[i], z[i], (a[i]+b[i]-length*x[i]-thickness*z[i])/2] for i in range(3)]
    check = _compare_solid(source, _mounted(_reference(length, **args), frame))
    return dict(source_length_mm=length, source_check=check, profile=args)


def _pose_check(expected, parts, capture, digests):
    """Match by part identity and physical position. SW occurrence order can change."""
    remaining = dict(expected)
    matches = {}
    identities = {part: (getattr(capture, part+"_native_sha256"), getattr(capture, part+"_configuration"))
                  for part in ("board", "riser")}
    if capture.gauge:
        identities["gauge"] = (capture.gauge.native_sha256, capture.gauge.configuration)
    if capture.rest:
        identities["rest"] = (capture.rest.native_sha256, capture.rest.configuration)
    for instance, (path, config, matrix) in parts.items():
        identity = (digests[path], config)
        choices = [key for key, (part, pose) in remaining.items()
                   if identity == identities[part]
                   and all(abs(matrix[i][j]-pose[i][j]) <= (1e-5 if j == 3 else 1e-8)
                           for i in range(3) for j in range(4))]
        if len(choices) != 1:
            continue
        key, = choices
        matches[key] = instance
        del remaining[key]
    return dict(matched=not remaining and len(matches) == len(parts), matched_instances=matches,
                missing=sorted(remaining), unexpected=sorted(parts.keys() - set(matches.values())))


def _components(board, layout, profile, height):
    """The local +X pilot touches the lower board after a +90° rotation about Y."""
    members = []
    poses = {}
    for key, z in (("Lower", 0.), ("Upper", height-board.thickness_mm)):
        members.append(dict(id=key, source="part:ModuleBoard", place=dict(mode="fixed", offset=[0, 0, z])))
        poses[key] = ("board", [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, z]])
        if key == "Lower" and board.stack.fastening:
            # Put the recess on the outside, keeping the two identical parts.
            members[-1]["place"].update(rotate=[180, 0, 0], offset=[0, 0, board.thickness_mm])
            poses[key] = ("board", [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, board.thickness_mm]])
    for i, (x, _) in enumerate(layout["centers_mm"][::2], 1):
        key = f"Riser_{i}"
        offset = x-profile["thickness"]/2
        members.append(dict(id=key, source="part:StationRiser",
                            place=dict(mode="fixed", offset=[offset, 0, height/2], rotate=[0, 90, 0])))
        poses[key] = ("riser", [[0, 0, 1, offset], [0, 1, 0, 0], [-1, 0, 0, height/2]])
    return members, poses


def _joint_check(report, board, parts, matches):
    """Compare the mating centre points using both readback transforms, not assembly order."""
    layout, info = report["board"], report["stack"]
    rows = []

    def point(key, x, y, z):
        matrix = parts[matches[key]][2]
        return [r[0]*x+r[1]*y+r[2]*z+r[3] for r in matrix[:3]]

    for i, (x, y) in enumerate(layout["centers_mm"]):
        riser = f"Riser_{i//2+1}"
        for side, sign, level in (("Lower", 1, board.thickness_mm), ("Upper", -1, 0.)):
            flipped = side == "Lower" and board.stack.fastening
            plate_point = point(side, x, -y if flipped else y, 0 if flipped else level)
            pilot_point = point(riser, sign*info["length_mm"]/2, math.copysign(info["profile"]["pitch"]/2, y),
                                info["profile"]["thickness"]/2)
            rows.append(dict(board=side, riser=riser, entry_mm=plate_point, pilot_mm=pilot_point,
                             mismatch_mm=math.dist(plate_point, pilot_point)))
    passages = []
    if board.product_row and board.product_row.rest:
        row = report["product_row"]
        seat = row["options"][row["selected"]]["rest"]
        for i, (x, y) in enumerate(layout["centers_mm"]):
            rest = f"Rest_{i//2+1}"
            center = point("Upper", x, y, board.thickness_mm)
            u, v = seat["passages_xy_mm"][i % 2]
            bottom = point(rest, u, v, 0)
            passages.append(dict(rest=rest, board_mm=center, bottom_mm=bottom, mismatch_mm=math.dist(center, bottom)))
    worst = max(row["mismatch_mm"] for row in rows + passages)
    return dict(pairs=rows, rest_passages=passages, max_mismatch_mm=worst, numerical_limit_mm=1e-5,
                matched=worst <= 1e-5)


def _fasten(board, layout, info, poses, components):
    stack = board.stack
    fit = stack.fastening
    params = fit.screws
    profile = info["profile"]
    issues = info["issues"]
    major, pitch, _, _ = ext_thread(fit.thread)
    if ((major, pitch) != (params.major_mm, params.pitch_mm)
            or tap_drill(fit.thread) != profile["diameter"]):
        issues.append("thread_identity")
    if any(o.root_mm is None for o in params.options):
        issues.append("root_unknown")
    if params.grip_error_mm < stack.plate_tolerance_mm or params.pilot_depth_error_mm > stack.tip_overrun_mm:
        issues.append("inconsistent_limits")
    if params.min_web_mm <= 0:
        issues.append("missing_seat_web_limit")
    thickness, width, spacing, diameter, loss, minimum = map(
        lambda v: Decimal(str(v)), (profile["thickness"], profile["width"], profile["pitch"], major,
                                    fit.edge_loss_mm, fit.min_edge_web_mm))
    edge = min(thickness, width-spacing)/2
    web = min(edge-diameter/2, spacing-diameter)-loss
    info["thread_edge_web_mm"] = float(web)
    if web < minimum:
        issues.append("thread_edge_web")
    if issues:
        return
    grip = float(Decimal(str(board.thickness_mm))-Decimal(str(layout["seat_depth_mm"])))
    upper = float(Decimal(str(stack.height_mm))-Decimal(str(board.thickness_mm)))
    sites = [
        MountingSite(tap=f"Riser_{i//2+1}", plate=side, entry_mm=(x, y, z), inward=(0, 0, sign),
                     drill_diameter_mm=profile["diameter"], drill_depth_mm=profile["depth"],
                     clearance_diameter_mm=layout["diameter_mm"], web_mm=grip,
                     seat_diameter_mm=layout["seat_diameter_mm"], seat_depth_mm=layout["seat_depth_mm"])
        for i, (x, y) in enumerate(layout["centers_mm"])
        for side, sign, z in (("Lower", 1, board.thickness_mm), ("Upper", -1, upper))]
    joint = CounterboreJoint(**params.model_dump(), sites=sites, tap_type="blind",
                             thread_depth_mm=fit.thread_depth_mm)
    search = fit.clearance_search
    screen = info["screw_screen"] = search_clearance(joint, search) if search else plan_counterbore_joint(joint)
    if screen["selected"] is None:
        issues.append("selection_review" if screen["status"] == "review_required" else "screw_fit")
        return
    if search:
        sites = [MountingSite.model_validate(site) for site in screen["trial"]["sites"]]
    if fit.required_sites is not None:
        def key(s):
            return s.tap, s.plate, s.entry_mm

        info["schedule_matched"] = sorted(sites, key=key) == sorted(fit.required_sites, key=key)
        if not info["schedule_matched"]:
            issues.append("mounting_schedule")
            return
    gauge = PartSpec.model_validate(screen["trial"]["part"])
    if gauge.part_no.casefold() in {n.casefold() for n in (board.part_no, stack.riser_part_no, stack.assembly_part_no)}:
        raise ValueError("duplicate gauge number")
    info["gauge_checks"] = summarize(check_part(resolve_part(gauge)))
    if not info["gauge_checks"]["passed"]:
        issues.append("gauge_rules")
        return
    for part, site in zip(screen["trial"]["components"], sites, strict=True):
        x, y, z = site.entry_mm
        sign = site.inward[2]
        head = z-sign*(grip+params.head_height_mm)
        if part["id"] in poses:
            raise ValueError("gauge prefix collides with assembly instances")
        poses[part["id"]] = ("gauge", [[sign, 0, 0, x], [0, 1, 0, y], [0, 0, sign, head]])
        components.append(part)
    return gauge, sites


@screening_only
def _compare_stock(request, report, ends, reference, *, neighbors=None):
    """Replan each pair at constant outside height. Never reuse readback for another design."""
    from .module_board import plan_board

    board = request.board
    fit = board.stack.fastening
    if fit.clearance_search and fit.clearance_search.review:
        raise ValueError("freeze one thickness before comparing reviewed bore and screw combinations")
    trials = []
    for value in dict.fromkeys([board.thickness_mm, *fit.alternative_thicknesses_mm]):
        candidate = request.model_copy(deep=True)
        candidate.board.thickness_mm = value
        candidate.board.built = candidate.board.stack.capture = None
        candidate.board.stack.fastening.alternative_thicknesses_mm = []
        if value != board.thickness_mm:
            candidate.board.stack.fastening.required_sites = None
        trial = dict(service=report["service"], flow_diagram=report["flow_diagram"], unresolved=[],
                     product_row=report.get("product_row"))
        plan_board(candidate, trial, ends)
        if trial["jobs"]:
            _plan_trial(candidate, trial, reference, None, neighbors=neighbors)
        info = trial.get("stack", {})
        options = info.get("screw_screen", {}).get("options", [])
        eligible = [o for o in options if not o["failures"] and trial["jobs"]]
        if fit.sample:
            eligible = [o for o in eligible if o["code"] == fit.sample.code]
        trials.append(dict(thickness_mm=value, length_mm=info.get("length_mm"),
                           schedule_matched=info.get("schedule_matched"),
                           issues=trial["board"]["issues"] + info.get("issues", []),
                           candidates=[o.get("model", o["code"]) for o in eligible],
                           rejected={o.get("model", o["code"]): o["failures"] for o in options if o["failures"]}))
    return dict(trials=trials, geometry_only=True, fixed_height_mm=board.stack.height_mm)


def plan_stack(request, report, data, observed=None, *, built=None, sample=None, neighbors=None):
    stack = request.board.stack
    if len(request.board.interfaces) != 1:
        raise ValueError("select one complete riser reference per trial")
    ends = report["board"]["interfaces"]
    reference = _identify(data, ends[0])
    if stack.fastening and stack.fastening.sample:
        from .learn.socket_cap import measure_socket_cap

        if sample is None:
            raise ValueError("expected a verified socket cap STEP")
        reference["cap_geometry"] = measure_socket_cap(sample)
    if stack.fastening and stack.fastening.alternative_thicknesses_mm:
        report["stock_screen"] = _compare_stock(request, report, ends, reference, neighbors=neighbors)
    if report["jobs"]:
        _plan_trial(request, report, reference, observed, built=built, neighbors=neighbors)


def _plan_trial(request, report, reference, observed, *, built=None, neighbors=None):
    from .learn.step_sections import _compare_solid

    board, layout = request.board, report["board"]
    stack = board.stack
    if len({s.casefold() for s in (board.part_no, stack.assembly_part_no, stack.riser_part_no)}) != 3:
        raise ValueError("distinct assembly, board and riser numbers required")
    base_job, = report["jobs"]
    report["jobs"] = []
    info = report["stack"] = dict(reference)
    issues = info["issues"] = []
    info.update(assumptions=stack.model_dump(mode="json"), production_release=False, fastening_verified=False)
    report["unresolved"].append("双板与立板仅试排，未验证紧固、承载、变形、工作区和实际安装顺序")
    if not info["source_check"]["matched"]:
        issues.append("reference_geometry")
        return
    profile = info["profile"]
    if stack.fastening and stack.fastening.pilot_depth_mm is not None:
        info["source_profile"] = profile
        profile = info["profile"] = dict(profile, depth=stack.fastening.pilot_depth_mm)

    def mm(v):
        return Decimal(str(v))

    length = mm(stack.height_mm)-2*mm(board.thickness_mm)
    spread = 2*mm(stack.riser_tolerance_mm)
    error = 2*mm(stack.plate_tolerance_mm)+mm(stack.riser_tolerance_mm)
    point = profile["diameter"]/2/math.tan(math.radians(profile["angle"]/2))
    web = length-mm(stack.riser_tolerance_mm)-2*(mm(profile["depth"])+mm(point)+mm(stack.tip_overrun_mm))
    info.update(length_mm=float(length), height_error_mm=float(error), riser_spread_mm=float(spread),
                nominal_point_mm=point, min_tip_web_mm=float(web))
    if board.thickness_mm <= stack.plate_tolerance_mm or error > mm(stack.height_tolerance_mm):
        issues.append("height")
    if spread > mm(stack.max_riser_spread_mm):
        issues.append("spread")
    if web < mm(stack.min_tip_web_mm):
        issues.append("opposed_drills")
    if issues:
        return
    components, poses = _components(board, layout, profile, stack.height_mm)
    fit = stack.fastening
    rest = board.product_row and board.product_row.rest
    sites = []
    if fit:
        trial = _fasten(board, layout, info, poses, components)
        if not trial:
            return
        gauge, sites = trial
        if fit.sample:
            cap = info["cap_check"] = check_cap(
                fit, reference["cap_geometry"], info["screw_screen"], sites, neighbors=neighbors, rest=rest)
            issues.extend(cap["issues"])
            if issues:
                return
            report["unresolved"].append("仍需核实螺钉根部圆角、有效螺纹、现场净空与邻件覆盖范围")
        if fit.clearance_search:
            from .module_board import apply_clearance

            apply_clearance(layout, base_job, board, sites[0], built)
            if layout["issues"]:
                issues.append("board_check")
                return
        report["unresolved"].append("量规代替螺钉，螺纹及公差带仅供试算，另核头下圆角、承载、预紧、防松和工具空间")
    if rest:
        from .row_rest import rest_job

        row = report["product_row"]
        seat = row["options"][row["selected"]]["rest"]
        if rest.part_no.casefold() in {n.casefold() for n in (
                board.part_no, stack.riser_part_no, stack.assembly_part_no, *([gauge.part_no] if fit else []))}:
            raise ValueError("duplicate rest number")
        job, info["rest_checks"] = rest_job(request, seat)
        if not info["rest_checks"]["passed"]:
            issues.append("rest_rules")
            return
        angle = seat["rotation_deg"]
        c, s = (0, 1) if angle else (1, 0)
        for i, (x, _) in enumerate(layout["centers_mm"][::2], 1):
            key = f"Rest_{i}"
            if key in poses:
                raise ValueError("rest instance name collides with gauge")
            poses[key] = ("rest", [[c, -s, 0, x], [s, c, 0, 0], [0, 0, 1, stack.height_mm]])
            components.append(dict(id=key, source="part:StationRest",
                                   place=dict(mode="fixed", offset=[x, 0, stack.height_mm], rotate=[0, 0, angle])))
    if stack.capture:
        if not observed or not layout.get("export_check", {}).get("matched"):
            raise ValueError("require both STEP exports and native structure")
        solid, parts, digests, gauge_step, rest_step = observed
        if bool(rest) != bool(stack.capture.rest):
            raise ValueError("rest capture must match the support trial")
        if rest:
            from .row_rest import _reference as rest_reference

            info["rest_export_check"] = _compare_solid(rest_step, rest_reference(rest, seat))
            if not info["rest_export_check"]["matched"]:
                issues.append("rest_export_check")
        if bool(fit) != bool(stack.capture.gauge):
            raise ValueError("gauge capture must match the fastening trial")
        if fit:
            expected = gauge_solid(fit.screws, info["screw_screen"], sites[0].web_mm, profile["diameter"]/2)
            info["gauge_export_check"] = _compare_solid(gauge_step, expected)
            if not info["gauge_export_check"]["matched"]:
                issues.append("gauge_export_check")
        info["export_check"] = _compare_solid(solid, _reference(float(length), **profile))
        info["pose_check"] = _pose_check(poses, parts, stack.capture, digests)
        if info["pose_check"]["matched"]:
            info["joint_check"] = _joint_check(report, board, parts, info["pose_check"]["matched_instances"])
            if not info["joint_check"]["matched"]:
                issues.append("joint_check")
        for key in ("export_check", "pose_check"):
            if not info[key]["matched"]:
                issues.append(key)
        if issues:
            return

    riser = opposed_part(length, profile, fit=fit, name="StationRiser", part_no=stack.riser_part_no,
                          title="工位核对立板", material=stack.material, surface_treatment=stack.surface_treatment)
    info["checks"] = summarize(check_part(resolve_part(riser)))
    if not info["checks"]["passed"]:
        issues.append("riser_rules")
        return
    title = dict(Project=request.project, revision=request.revision, designer="AI")
    base_job["drawing"]["title_block"]["Quantity"] = "2"
    base_job["drawing"]["overall_plus_minus_mm"] = dict(z=stack.plate_tolerance_mm)
    note = "螺纹与公差带为试算值。" if fit else "两端按底孔试画，螺纹待核。"
    sheet = DrawingSpec(model=riser.name, sheet="A3", orientation="landscape", part_left_reserve_mm=40,
                        overall_plus_minus_mm=dict(x=stack.riser_tolerance_mm),
                        title_block=dict(title, Quantity=str(board.active), QuantityLayout="GBAboveDescription"),
                        notes=["仅核对孔位与高度，禁止投产。", note]).for_ai()
    assembly = AssemblySpec(name="StationStack", part_no=stack.assembly_part_no, title="多工位双板试排",
                            components=components, mounting_sites=sites)
    note = "沉孔朝外，量规代替螺钉，禁止采购。" if fit else "紧固方式及工作空间待核。"
    drawing = DrawingSpec(model=assembly.name, sheet="A2", title_block=title, sections="none",
                          views=[dict(type=v) for v in ("front", "top", "left", "iso")], balloon_view="left",
                          notes=["仅作几何试排，禁止投产。", note]).for_ai()
    report.update(jobs=[base_job, dict(part=riser.model_dump(mode="json"), drawing=sheet.planning_payload())],
                  assembly=assembly.model_dump(mode="json"), assembly_drawing=drawing.planning_payload())
    if fit:
        gauge_sheet = DrawingSpec(model=gauge.name, sheet="A3", orientation="landscape",
                                  title_block=dict(title, Quantity=str(len(sites)), QuantityLayout="GBAboveDescription"),
                                  notes=["试装包络，无螺纹，禁止采购及投产。"]).for_ai()
        report["jobs"].append(dict(part=gauge.model_dump(mode="json"), drawing=gauge_sheet.planning_payload()))
        if fit.required_sites:
            report["required_mounting_sites"] = [site.model_dump(mode="json") for site in fit.required_sites]
        else:
            report["unresolved"].append("缺独立安装位清单，需单独确认各孔位和支承面")
    if rest:
        report["jobs"].append(job)

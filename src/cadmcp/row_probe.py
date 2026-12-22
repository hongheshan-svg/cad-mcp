"""One removable, top-reading comparison plate for a row of guided nests."""
import math
from itertools import combinations

from pydantic import Field, StrictBool, StrictInt, model_validator

from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_fit import DiameterBand
from .learn.orientation_ports import _floors, _spot
from .learn.step_pair import _bounds, _common, _mounted
from .learn.tripod import Distance, _backed, _top, load_registered_parts
from .probe_seating import ProbeSeating, plan_seating
from .rules import check_part, summarize
from .slot_layout import Allowance


class ProbeExport(Strict):
    file: Label
    sha256: Digest


class ProbeReading(Strict):
    variant: Label
    station: StrictInt = Field(ge=1, le=24)
    setup_confirmed: StrictBool
    distances_mm: tuple[Distance | None, Distance | None] = Field(
        description="从板下表面向下量至工件，按小孔 A、大孔 B 排序，缺测填 null")


class KeyLimits(Strict):
    required_block_mm: Distance
    required_gap_mm: Distance
    height_error_mm: Allowance


class ProbeRegistration(Strict):
    basis: Label
    pin_diameters_mm: tuple[Distance, Distance] = Field(description="沿局部 X 从小到大，柱与判向板一体加工")
    diametral_clearance_mm: Distance
    pin_deviation_mm: DiameterBand = Field(description="两柱共用的有符号直径下偏差、上偏差")
    bore_deviation_mm: DiameterBand = Field(description="两孔共用的有符号直径下偏差、上偏差")
    axis_error_mm: Allowance = Field(description="每对孔柱的综合轴位偏差上界，含孔距和柱距误差")
    extension_mm: Distance = Field(description="定位柱超过支脚的长度")
    axial_error_mm: Allowance = Field(description="含柱端、支脚、板厚和接触面的轴向偏差合计")
    feature_error_mm: Allowance = Field(description="除孔柱定位浮动外的轮廓与测轴剩余误差上界")


class TopProbe(Strict):
    basis: Label
    part_no: Label
    revision: Label
    material: Label
    surface_treatment: Label | None = None
    thickness_mm: Distance
    leg_diameter_mm: Distance
    leg_height_mm: Distance
    bore_diameters_mm: tuple[Distance, Distance]
    minimum_web_mm: Distance
    minimum_gap_mm: Distance
    position_error_mm: Allowance = Field(description="单边孔柱轮廓、对准和架设位置总偏差上界")
    beam_radius_mm: Distance
    max_recess_mm: Distance
    channel_error_mm: Allowance
    common_height_error_mm: Allowance
    differential_error_mm: Allowance
    key_limits: KeyLimits | None = Field(None, description="同一测点另试算上方挡键的轴向高度区间")
    registration: ProbeRegistration | None = None
    seating: ProbeSeating | None = None
    readings: list[ProbeReading] = Field(default_factory=list, max_length=128)
    built: ProbeExport | None = None

    @model_validator(mode="after")
    def distinct(self):
        a, b = self.bore_diameters_mm
        if a/2 <= self.beam_radius_mm+self.position_error_mm or b <= a:
            raise ValueError("require distinct ordered bores and a clear beam")
        return self


def _classify(reading, sites, probe, count):
    if reading.station > count or reading.variant not in sites:
        return "unknown_setup"
    if not reading.setup_confirmed:
        return "unconfirmed_setup"
    a, b = reading.distances_mm
    if a is None or b is None:
        return "missing_channel"
    site = sites[reading.variant]
    tol = probe.channel_error_mm + probe.common_height_error_mm + probe.differential_error_mm
    for name, high, low in (("forward_candidate", a, b), ("reverse_candidate", b, a)):
        if (abs(low-site["flat_distance_mm"]) <= tol+1e-9
                and abs(high-site["recess_distance_mm"]) <= tol+1e-9
                and site["delta_mm"][0]-1e-9 <= high-low <= site["delta_mm"][1]+1e-9):
            return name
    return "indeterminate"


def _feet(q, size):
    x, y = [a/2-q.leg_diameter_mm/2-q.position_error_mm-q.minimum_web_mm for a in size]
    return [[-x, -y], [-x, y], [x, 0.]]


def register_probe(row, seat, span):
    """Design both halves together, before the bearing plate enters the stack."""
    from .row_rest import _land

    q, rest = row.probe, row.rest
    fit = q.registration
    size = seat["size_xy_mm"]
    feet = _feet(q, size)
    x, y = feet[-1][0], feet[1][1]
    reg = seat["registration"] = dict(issues=[], production_release=False, retention_verified=False)
    issues = reg["issues"]
    if min(x, y) <= 0:
        issues.append("registration_space")
        return
    # Offset the pin line from the centre, midway between the single and paired feet.
    dy = round(y/2, 1)
    a, b = fit.pin_diameters_mm
    clearance, axis = fit.diametral_clearance_mm, fit.axis_error_mm
    pin_limits = [fit.pin_deviation_mm.limits(d) for d in (a, b)]
    bore_limits = [fit.bore_deviation_mm.limits(d+clearance) for d in (a, b)]
    gap = min(h[0]-p[1] for h, p in zip(bore_limits, pin_limits, strict=True))/2-axis
    slip = max(h[1]-p[0] for h, p in zip(bore_limits, pin_limits, strict=True))/2+axis
    block = (pin_limits[1][0]-bore_limits[0][1])/2
    # Midpoint translation <= slip. The difference of endpoint motions is
    # bounded by 2*slip, so the rotation chord per unit length is <= slip/x.
    reach = math.hypot(size[0]/2, size[1]/2+dy)
    bound = slip*(1+reach/x)+fit.feature_error_mm
    depth = fit.extension_mm-fit.axial_error_mm
    bottom = rest.base_thickness_mm-fit.extension_mm-fit.axial_error_mm
    reg.update(min_radial_gap_mm=gap, swapped_radial_block_mm=block, tolerance_verified=False,
               min_engagement_mm=depth, min_bottom_gap_mm=bottom, max_axis_shift_mm=slip,
               required_position_budget_mm=bound)
    if gap <= 1e-7 or block <= 1e-7:
        issues.append("registration_fit")
    if depth <= 1e-7 or bottom < q.minimum_gap_mm:
        issues.append("registration_depth")
    if bound > q.position_error_mm or max(0., fit.pin_deviation_mm.upper)/2+axis > fit.feature_error_mm:
        issues.append("registration_budget")
    if issues:
        return
    pins = reg["pins"] = [dict(rest_xy_mm=[u, dy], plate_xy_mm=[u, -dy], diameter_mm=d,
                               bore_mm=d+clearance, pin_limits_mm=pin_limits[i], bore_limits_mm=bore_limits[i])
                          for i, (u, d) in enumerate(((-x, a), (x, b)))]
    g = rest.guides
    fixed = [(h, rest.passage_mm/2+rest.clearance_loss_mm) for h in seat["passages_xy_mm"]]
    fixed.extend((p, rest.pad_diameter_mm/2+rest.pad_error_mm) for p in seat["support"]["plate_xy_mm"])
    fixed.extend((p, g.guide_diameter_mm/2+g.radial_float_mm) for p in seat["guides"]["guide_xy_mm"])
    holes = [(p["rest_xy_mm"], max(p["bore_mm"], p["bore_limits_mm"][1])/2+axis) for p in pins]
    e = q.position_error_mm
    web = math.dist(*[pt for pt, _ in holes])-sum(r for _, r in holes)
    for (pt, rh), pin in zip(holes, pins, strict=True):
        radius = pin["diameter_mm"]/2+e
        flipped = [-v for v in pt]
        web = min(web, _land(pt, rh, size), _land(pt, radius, size),
                  *(math.dist(pt, v)-rh-r for v, r in fixed),
                  *(math.dist(pin["plate_xy_mm"], f)-max(rh, radius)-q.leg_diameter_mm/2-e for f in feet))
        if (abs(pt[0])-radius-float(span[0])/2 < q.minimum_gap_mm
                or min(math.dist(pt, v)-radius-r for v, r in fixed) < q.minimum_gap_mm
                or min(math.dist(flipped, v)-radius-r for v, r in fixed+holes) < q.minimum_gap_mm):
            issues.append("registration_clearance")
            return
    reg["minimum_web_mm"] = web
    if web < max(q.minimum_web_mm, rest.min_land_mm):
        issues.append("registration_web")


def _reference(q, size, feet, ports, pins=()):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder

    a, b = size
    t = q.thickness_mm
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-a/2, -b/2, 0), a, b, t).Solid()
    for x, y in feet:
        post = _cylinder((x, y, 0), (0, 0, 1), q.leg_diameter_mm/2, 0, t+q.leg_height_mm)
        shape = BRepAlgoAPI_Fuse(shape, post).Shape()
    for pin in pins:
        post = _cylinder((*pin["plate_xy_mm"], 0), (0, 0, 1), pin["diameter_mm"]/2, 0,
                         t+q.leg_height_mm+q.registration.extension_mm)
        shape = BRepAlgoAPI_Fuse(shape, post).Shape()
    for (x, y), d in zip(ports, q.bore_diameters_mm, strict=True):
        hole = _cylinder((x, y, 0), (0, 0, 1), d/2, -1, t+1)
        shape = BRepAlgoAPI_Cut(shape, hole).Shape()
    return shape


def _job(project, q, size, feet, ports, pins=()):
    features = [dict(feature="boss", name=f"Leg{i}", face="top", height="LegH",
                     profile=dict(shape="circle", diameter="LegD", center=pt))
                for i, pt in enumerate(feet, 1)]
    params = {}
    if pins:
        params["PinH"] = q.leg_height_mm+q.registration.extension_mm
        for i, pin in enumerate(pins, 1):
            params[f"PinD{i}"] = pin["diameter_mm"]
            features.append(dict(feature="boss", name=f"Pin{i}", face="top", height="PinH",
                                 profile=dict(shape="circle", diameter=f"PinD{i}", center=pin["plate_xy_mm"])))
    for name, pt in zip(("A", "B"), ports, strict=True):
        features.append(dict(feature="hole", name="Port"+name, face="top", type="simple",
                             depth="through", size="Bore"+name, positions=[pt]))
    part = PartSpec(name="DirectionPlate", part_no=q.part_no, title="双孔判向试验板", material=q.material,
                    surface_treatment=q.surface_treatment,
                    parameters=dict(Length=size[0], Width=size[1], BaseT=q.thickness_mm,
                                    LegH=q.leg_height_mm, LegD=q.leg_diameter_mm,
                                    BoreA=q.bore_diameters_mm[0], BoreB=q.bore_diameters_mm[1], **params),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                              thickness="BaseT"), features=features)
    notes = ["三脚朝下，小孔为A，大孔为B。", "换件前移走，仅作判向试验，禁止投产。"]
    if pins:
        notes.append("两定位柱配承托件，配合公差待核。")
    sheet = DrawingSpec(model=part.name, sheet="A3", scale=2, sections="none",
                        views=[dict(type=v) for v in ("front", "top")],
                        title_block=dict(Project=project, revision=q.revision, designer="AI",
                                         Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=notes).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(
        check_part(resolve_part(part)))


def plan_probe(request, report, paths, exported=None, rest_export=None, bridge_export=None):
    """Plan only after the underlying row is feasible. Never add the tool to its BOM."""
    from .learn.step_sections import _compare_solid
    from .row_rest import _land, _reference as rest_reference

    board = request.board
    row = board.product_row
    rest, q = row.rest, row.probe
    layout = report["product_row"]
    seat = layout["options"][layout["selected"]]["rest"]
    issues = []
    out = report["probe"] = dict(issues=issues, production_release=False, sensor_verified=False,
                                 mechanical_prevention_verified=False, permanent_component=False)
    numbers = [j["part"]["part_no"] for j in report["jobs"]] + [board.stack.assembly_part_no]
    if q.part_no.casefold() in {n.casefold() for n in numbers}:
        raise ValueError("inspection tool needs a separate part number")
    size = seat["size_xy_mm"]
    e = q.position_error_mm
    r = q.leg_diameter_mm/2+e
    feet = _feet(q, size)
    x, y = feet[-1][0], feet[1][1]
    pins = seat.get("registration", {}).get("pins", [])
    out.update(size_xy_mm=size, leg_xy_mm=feet)
    g = rest.guides
    keepouts = [(h, rest.passage_mm/2+rest.clearance_loss_mm) for h in seat["passages_xy_mm"]]
    keepouts.extend((p, rest.pad_diameter_mm/2+rest.pad_error_mm) for p in seat["support"]["plate_xy_mm"])
    keepouts.extend((p, g.guide_diameter_mm/2+g.radial_float_mm) for p in seat["guides"]["guide_xy_mm"])
    clearance = min(math.dist(f, h)-r-rh for f in feet for h, rh in keepouts)
    # All three legs lie outside the full swept product envelope along X.
    side_gap = x-r-layout["process_span_mm"][0]/2
    out.update(leg_feature_gap_mm=clearance, leg_product_gap_mm=side_gap)
    if (min(x, y) <= 0 or min(math.dist(a, b) for a, b in combinations(feet, 2)) < 2*r+q.minimum_web_mm
            or min(clearance, side_gap) < q.minimum_gap_mm or rest.inset_mm <= e):
        issues.append("leg_clearance")
        return
    parts = row.variants + row.shared
    bodies, _ = load_registered_parts(paths, parts)
    ox, oy = row.datum_xy_mm
    level = rest.pad_height_mm-seat["process_contact_z_mm"]
    placed = [_mounted(body, [[1, 0, 0, -ox], [0, 1, 0, -oy], [0, 0, 1, level]]) for body in bodies]
    top = max(rest.pad_height_mm+g.projection_above_support_mm+g.height_error_mm,
              *(_bounds(body)[1][2] for body in placed))
    out["overhead_gap_mm"] = q.leg_height_mm-top-q.common_height_error_mm
    if out["overhead_gap_mm"] < q.minimum_gap_mm:
        issues.append("overhead_clearance")
        return
    groups = []
    for body in placed[:len(row.variants)]:
        faces, _, z = _top(body)
        groups.append((faces, z, _floors(body, z, q.max_recess_mm)))
    errors = 2*q.channel_error_mm+q.differential_error_mm
    angle = math.radians(g.pose_limit.yaw_deg)
    options = []
    rejected = out["rejected"] = []
    for u, v in sorted({center for _, center in groups[0][2]}):
        # The native part has feet up. Rotate 180 degrees about X for use.
        ports = [[u, -v], [-u, v]]
        radii = [d/2+e for d in q.bore_diameters_mm]
        web = min(math.dist(*ports)-sum(radii),
                  *(math.dist(pin["plate_xy_mm"], p)-pin["diameter_mm"]/2-e-rad
                    for pin in pins for p, rad in zip(ports, radii, strict=True)),
                  *(_land(p, rad, size) for p, rad in zip(ports, radii, strict=True)),
                  *(math.dist(f, p)-r-rad for f in feet for p, rad in zip(ports, radii, strict=True)))
        required = q.beam_radius_mm+e+row.edge_allowance_mm+2*math.hypot(u, v)*math.sin(angle/2)
        candidate = dict(port_xy_mm=ports, web_mm=web, required_radius_mm=required)
        if web < q.minimum_web_mm:
            rejected.append(dict(candidate, reason="stock_or_leg"))
            continue
        sites = {}
        for part, body, group in zip(row.variants, placed[:len(row.variants)], groups, strict=True):
            spot = _spot(body, group, (u, v), required, (0., 0.))
            if not spot or not _backed(body, -u, -v, group[1], required, .001):
                rejected.append(dict(candidate, reason="target_or_reference"))
                break
            depth = spot["depth_mm"]
            if depth-errors <= 1e-7:
                rejected.append(dict(candidate, reason="overlapping_bands"))
                break
            floor = group[1]-depth
            if (any(_bounds(s)[1][2] >= floor-1e-6 for s in placed[len(groups):])
                    or rest.pad_height_mm+g.projection_above_support_mm+g.height_error_mm >= floor-1e-6):
                rejected.append(dict(candidate, reason="obstruction_not_excluded"))
                break
            flat = q.leg_height_mm-group[1]
            sites[part.name] = dict(**spot, flat_distance_mm=flat, recess_distance_mm=flat+depth,
                                    delta_mm=[depth-errors, depth+errors])
        else:
            residual = min(min(s["spot_radius_mm"], s["reference_radius_mm"]) for s in sites.values())-required
            if key := q.key_limits:
                # Absolute projection measured down from a common tool datum.
                # A usable axial interval is necessary, but cannot prove lateral fit.
                lower = max(s["flat_distance_mm"] for s in sites.values())+key.required_block_mm+key.height_error_mm
                upper = min(s["recess_distance_mm"] for s in sites.values())-key.required_gap_mm-key.height_error_mm
                candidate["key_screen"] = dict(min_projection_mm=lower, max_projection_mm=upper,
                                               interval_open=upper-lower > 1e-7, lateral_fit_verified=False)
            options.append(dict(**candidate, variants=sites, residual_radius_mm=residual))
    out["viable_sites"] = len(options)
    if not options:
        issues.append("no_distinct_pair")
        return
    best = out["selected"] = max(options, key=lambda a: (a["residual_radius_mm"], a["web_mm"]))
    if row.closure:
        from .product_closure import compare_probe_heights

        if issue := compare_probe_heights(row, layout, out):
            issues.append(issue)
            return
    ports = best["port_xy_mm"]
    ref = _reference(q, size, feet, ports, pins)
    if exported is not None:
        out["export_check"] = _compare_solid(exported, ref)
        if not out["export_check"]["matched"]:
            issues.append("probe_export_check")
            return
    h = rest.base_thickness_mm+q.leg_height_mm+q.thickness_mm
    tool = _mounted(ref if exported is None else exported, [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, h]])
    support = rest_reference(rest, seat) if rest_export is None else rest_export
    out["rest_overlap_mm3"] = _common(tool, support)
    if out["rest_overlap_mm3"] or not all(_backed(support, a, -b, rest.base_thickness_mm, r, .001)
                                         for a, b in feet):
        issues.append("leg_support")
        return
    if pins:
        reverse = _mounted(tool, [[-1, 0, 0, 0], [0, -1, 0, 0], [0, 0, 1, 0]])
        volume = _common(reverse, support)
        expected = sum(math.pi*(p["diameter_mm"]/2)**2 for p in pins)*q.registration.extension_mm
        out["registration"] = dict(**seat["registration"], half_turn_overlap_mm3=volume,
                                   expected_pin_volume_mm3=expected, aligned_half_turn_only=True,
                                   both_exports_checked=rest_export is not None and exported is not None)
        if not math.isclose(volume, expected, rel_tol=1e-6) or volume <= 1e-7:
            issues.append("registration_reverse")
            return
        report["unresolved"].append("偏置双柱仅核对检测板与承托件的相对朝向，另核承托件朝向、偏插、倾斜、卡滞和实测公差")
    job, out["checks"] = _job(request.project, q, size, feet, ports, pins)
    if not out["checks"]["passed"]:
        issues.append("probe_rules")
        return
    out.update(job=job, assessments=[_classify(s, best["variants"], q, board.active) for s in q.readings],
               placements=[])
    base_z = board.stack.height_mm+h
    for i, (x, _) in enumerate(report["board"]["centers_mm"][::2], 1):
        # Rotate the as-drawn plate about X first and then index it about Z.
        xy = [[x+v, u] if seat["rotation_deg"] else [x+u, -v] for u, v in ports]
        out["placements"].append(dict(station=i, offset_mm=[x, 0., base_z],
                                      rotate_xyz_deg=[180, 0, seat["rotation_deg"]],
                                      channel_xy_mm=xy, channel_datum_z_mm=base_z-q.thickness_mm))
    report["unresolved"].append("判向板轮流移放，需确认坐实、对准、移除、传感器及实际误差，不能阻止反装")
    if layout["overlaps"] or row.closure:
        out["assessments"] = ["product_state_unresolved"] * len(q.readings)
        report["unresolved"].append("产品合件状态待核，两个检测距离同时偏移时差值不变，暂停判向")
    if q.seating:
        plan_seating(request.project, q, tool, out, numbers, bridge_export)
        if out["seating"]["issues"]:
            out["assessments"] = ["seating_unresolved"] * len(q.readings)
        report["unresolved"].append("判向板按竖向刚体试算，不含工件夹紧、侧载、销孔受力或变形，不得用于设备设定")

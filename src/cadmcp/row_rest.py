"""One removable three-pad trial rest per station, in the workpiece's XY axes."""
import math
from itertools import combinations

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_motion import PoseLimit
from .learn.product_guides import GuidePattern, GuideStudy, screen_guides
from .learn.step_pair import _bounds, _common, _mounted
from .learn.tripod import Distance, TripodStudy, _centroid, _top, screen_tripod
from .pad_pressure import PadPressure, pressure_inputs, screen_pressure
from .receiver_cycle import TransportLoad, stability
from .rules import check_part, summarize
from .slot_layout import Allowance


class RestGuides(GuidePattern):
    basis: Label
    height_error_mm: Allowance = Field(description="柱顶相对承托面的高度偏差上界")
    pose_limit: PoseLimit

    @model_validator(mode="after")
    def check_height(self):
        if self.projection_above_support_mm - self.height_error_mm < .001:
            raise ValueError("no guaranteed guide projection above the pads")
        return self


class RowRest(Strict):
    basis: Label
    part_no: Label
    material: Label
    surface_treatment: Label | None = None
    shared_contact: Label | None = Field(None, description="接触的共用件名，省略时分别接触各款主体")
    pad_diameter_mm: Distance
    pad_height_mm: Distance
    base_thickness_mm: Distance
    inset_mm: Distance = Field(description="工位分区每边向内退让量")
    passage_mm: Distance = Field(description="避开原安装孔的两处通孔直径")
    clearance_loss_mm: Allowance = Field(description="通道单边损失，含位置和半径偏差")
    min_land_mm: Distance = Field(description="孔、凸台和外边间扣除误差后所需最小净距")
    pad_error_mm: Allowance
    minimum_depth_mm: Distance
    minimum_margin_mm: Distance
    pitch_xy_mm: tuple[Distance, Distance]
    guides: RestGuides | None = None
    transport: TransportLoad | None = Field(None, description="需要复用承托带件沿世界 Y 轴退出时，按所有单件变型和制停工况筛选支点")
    pressure: PadPressure | None = Field(None, description="复核每个支点的平均压强上界，需同时给 transport 和工件 STEP 质量依据")
    compact_step_mm: Distance | None = Field(None, description="无导向柱时按指定备料步距收短承托板，保留支点、孔位、边距与原工位分区上限")

    @model_validator(mode="after")
    def plain_stock(self):
        if self.pressure and (not self.transport or self.pressure.pad_material != self.material):
            raise ValueError("pad pressure requires transport and matching pad material")
        if self.transport and (self.guides or self.shared_contact):
            raise ValueError("transport requires plain pads and single products")
        if self.guides and self.compact_step_mm is not None:
            raise ValueError("compact stock requires a plain three-pad rest")
        return self


def _land(xy, r, size):
    return min(a/2-abs(x)-r for x, a in zip(xy, size))


def _reference(rest, info):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder

    a, b = info["size_xy_mm"]
    t = rest.base_thickness_mm
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-a/2, -b/2, 0), a, b, t).Solid()
    for x, y in info["passages_xy_mm"]:
        cutter = _cylinder((x, y, 0), (0, 0, 1), rest.passage_mm/2, -1, t+1)
        shape = BRepAlgoAPI_Cut(shape, cutter).Shape()
    for pin in info.get("registration", {}).get("pins", ()):
        cutter = _cylinder((*pin["rest_xy_mm"], 0), (0, 0, 1), pin["bore_mm"]/2, -1, t+1)
        shape = BRepAlgoAPI_Cut(shape, cutter).Shape()
    for x, y in info["support"]["plate_xy_mm"]:
        pad = _cylinder((x, y, 0), (0, 0, 1), rest.pad_diameter_mm/2, 0, t+rest.pad_height_mm)
        shape = BRepAlgoAPI_Fuse(shape, pad).Shape()
    if g := rest.guides:
        for x, y in info["guides"]["guide_xy_mm"]:
            post = _cylinder((x, y, 0), (0, 0, 1), g.guide_diameter_mm/2, 0,
                             t+rest.pad_height_mm+g.projection_above_support_mm)
            shape = BRepAlgoAPI_Fuse(shape, post).Shape()
    return shape


def plan_rest(row, bodies, direction, board, layout, *, measured=None):
    result = _layout(row, bodies, direction, board, layout, measured)
    rest = row.rest
    if rest.pressure and rest.pressure.alternative_diameters_mm:
        options = []
        for diameter in dict.fromkeys([rest.pad_diameter_mm, *rest.pressure.alternative_diameters_mm]):
            if diameter == rest.pad_diameter_mm:
                trial = result
            else:
                # Rebuild the seat and recheck material behind all pads. Never
                # transfer a successful STEP comparison to a changed diameter.
                candidate = row.model_copy(update={"rest": rest.model_copy(update={"pad_diameter_mm": diameter})})
                trial = _layout(candidate, bodies, direction, board, layout, measured)
            support = trial.get("support", {})
            transport = trial.get("transport", {})
            item = dict(diameter_mm=diameter, issues=trial["issues"])
            if not trial["issues"]:
                checks = transport["candidate"]["checks"]
                item.update(centers_mm=support["plate_xy_mm"], size_mm=trial["size_xy_mm"],
                            edge_residual_mm=min(support["edge_residual_mm"])+rest.pressure.edge_reserve_mm,
                            min_support_residual_mm=min(min(e["stop_margin_mm"], e["loaded_margin_mm"])
                                for c in checks.values() for e in c["edges"]),
                            mean_upper_mpa={name: c["pressure"]["peak_mean_upper_mpa"] for name, c in checks.items()})
            elif "first_over_limit" in transport:
                item["over_limit"] = transport["first_over_limit"]["product"]
            options.append(item)
        eligible = [t["diameter_mm"] for t in options if not t["issues"]]
        result["diameter_search"] = dict(options=options, eligible_mm=eligible, applied=False,
                                           requires_replan=True, production_release=False)
    return result


def _layout(row, bodies, direction, board, layout, measured):
    from .learn.product_guides import _pad_area

    rest = row.rest
    issues = []
    result = dict(issues=issues, production_release=False, retention_verified=False, load_verified=False)
    ox, oy = row.datum_xy_mm
    # Flip Y and Z together for the +Z face scanner. Its plate coordinates
    # undo the Y flip. This retains the original physical handedness.
    local = [_mounted(body, [[1, 0, 0, -ox], [0, -1, 0, oy], [0, 0, -1, 0]]) for body in bodies]
    parts = row.variants + row.shared
    if rest.shared_contact is None:
        indices = list(range(len(row.variants)))
    else:
        indices = [i for i, item in enumerate(parts) if i >= len(row.variants) and item.name == rest.shared_contact]
        if not indices:
            raise ValueError("unknown shared contact part")
    contacts = [local[i] for i in indices]
    others = [body for i, body in enumerate(local) if i not in indices]
    z = [_top(body)[2] for body in contacts]
    if max(z)-min(z) > 1e-6 or any(_bounds(body)[1][2] >= min(z)-1e-6 for body in others):
        issues.append("contact_plane")
        return result
    transverse = min(layout["pitch_mm"], layout["length_mm"]-(board.active-1)*layout["pitch_mm"])
    dims = [v-2*rest.inset_mm for v in (transverse, layout["width_mm"])]
    half = layout["pair_pitch_mm"]/2
    holes = [[0., -half], [0., half]]
    if direction == "Y":
        dims.reverse()
        holes = [[-half, 0.], [half, 0.]]
    hole_r = rest.passage_mm/2 + rest.clearance_loss_mm
    pad_r = rest.pad_diameter_mm/2 + rest.pad_error_mm
    result.update(size_xy_mm=dims, passages_xy_mm=holes, rotation_deg=90 if direction == "Y" else 0,
                  contact_parts=[parts[i].name for i in indices], process_contact_z_mm=-z[0])
    if (min(dims) <= 0 or min(_land(h, hole_r, dims) for h in holes) < rest.min_land_mm
            or 2*(half-hole_r) < rest.min_land_mm
            or rest.passage_mm-2*rest.clearance_loss_mm <= layout.get("seat_diameter_mm", layout["diameter_mm"])):
        issues.append("rest_passage")
        return result

    def lands(points):
        return [*(_land(p, pad_r, dims) for p in points),
                *(math.dist(p, h)-pad_r-hole_r for p in points for h in holes),
                *(math.dist(a, b)-2*pad_r for a, b in combinations(points, 2))]

    if rest.transport:
        if row.shared or not board.drive or not board.drive.moments:
            raise ValueError("transport requires individual products and a gravity reference")
        if rest.transport.center_error_mm < row.edge_allowance_mm:
            raise ValueError("center error must cover the placement allowance")
        context = dict(gravity_m_s2=board.drive.moments.gravity_m_s2, pad_error_mm=rest.pad_error_mm,
                       margin_mm=rest.minimum_margin_mm)
        centers = {part.name: _centroid(body) for part, body in zip(parts, local, strict=True)}
        pressure = pressure_inputs(rest, board.drive, measured) if rest.pressure else None
        screening = result["transport"] = dict(checked=0, rejected=0, production_release=False)

    def acceptable(points):
        if min(lands(points)) < rest.min_land_mm:
            return False
        if not rest.transport:
            return True

        def world(x, y):
            return (x, y) if direction == "X" else (-y, x)

        pads = [world(x, y) for x, y in points]
        checks = {name: stability(rest.transport, context, pads, (*world(x, -y), -h), -z[0])
                  for name, (x, y, h) in centers.items()}
        if pressure:
            for name, check in checks.items():
                if check["issues"]:
                    continue
                bearing = screen_pressure(pressure[name], rest.transport, context, pads, check)
                check["pressure"] = bearing
                check["issues"].extend(bearing["issues"])
                if bearing["issues"]:
                    screening.setdefault("first_over_limit", dict(pads_mm=pads, product=name, pressure=bearing))
        screening["checked"] += 1
        if any(c["issues"] for c in checks.values()):
            screening["rejected"] += 1
            screening.setdefault("first_rejected", dict(pads_mm=pads, checks=checks))
            return False
        screening["candidate"] = dict(pads_mm=pads, checks=checks)
        return True

    request = TripodStudy(variants=[parts[i] for i in indices], origin_xy_mm=(0, 0),
                          pad_diameter_mm=rest.pad_diameter_mm,
                          edge_allowance_mm=rest.pad_error_mm+(rest.pressure.edge_reserve_mm if rest.pressure else 0),
                          minimum_depth_mm=rest.minimum_depth_mm, minimum_margin_mm=rest.minimum_margin_mm,
                          pitch_mm=rest.pitch_xy_mm[1], x_pitch_mm=rest.pitch_xy_mm[0])
    trial = result["support"] = screen_tripod(
        contacts, request, shift_mm=row.edge_allowance_mm, extra_centers=[_centroid(body) for body in others],
        yaw_deg=rest.guides.pose_limit.yaw_deg if rest.guides else 0,
        accept=acceptable)
    if rest.pressure:
        trial["extra_edge_reserve_mm"] = rest.pressure.edge_reserve_mm
    if trial["reason"] != "geometric_candidate":
        if rest.transport:
            screening.pop("candidate", None)
            if screening["checked"] and screening["checked"] == screening["rejected"]:
                issues.append("receiver_support")
                if "first_over_limit" in screening:
                    issues.append("pad_mean_pressure")
        issues.append(trial["reason"])
        return result
    points = trial["plate_xy_mm"]
    if rest.compact_step_mm:
        from .module_board import _up
        from .slot_layout import _d

        # Preserve the station width along the row. Only trim the overhang
        # across the row, around the unchanged mounting datum.
        axis = 1 if direction == "X" else 0
        extent = max(abs(p[axis])+r for group, r in ((points, pad_r), (holes, hole_r)) for p in group)
        required = 2*(_d(extent)+_d(rest.min_land_mm))
        stock = float(_up(required, _d(rest.compact_step_mm)))
        original = dims[axis]
        dims[axis] = min(stock, original)
        result["stock"] = dict(axis="xy"[axis], original_mm=original, minimum_mm=float(required),
                               chosen_mm=dims[axis], area_saved_mm2=(original-dims[axis])*dims[1-axis])
        if min(lands(points)) < rest.min_land_mm:
            issues.append("compact_land")
            return result
    result["pad_land_mm"] = min(lands(points))
    areas = []
    for body in contacts:
        faces, _, level = _top(body)
        areas.extend(_pad_area(faces, x, -y, level, rest.pad_diameter_mm/2) for x, y in points)
    result["contact_areas_mm2"] = areas
    if any(abs(a-math.pi*rest.pad_diameter_mm**2/4) > 1e-6 for a in areas):
        issues.append("partial_support")
        return result
    if g := rest.guides:
        study = GuideStudy(**g.model_dump(include=set(GuidePattern.model_fields)), support=request,
                           plate_size_mm=dims, minimum_edge_mm=rest.min_land_mm,
                           minimum_spacing_mm=rest.min_land_mm, pose_limit=g.pose_limit)
        fit = dict(rejected_by=[], outer_radius_mm=g.guide_diameter_mm/2+g.radial_float_mm,
                   core_radius_mm=g.guide_diameter_mm/2-g.radial_float_mm,
                   minimum_height_mm=g.projection_above_support_mm-g.height_error_mm,
                   maximum_height_mm=g.projection_above_support_mm+g.height_error_mm)
        # Every non-contacting solid uses the same Z origin as the contact
        # surface, including parts that sit clear of that plane.
        moving = [_mounted(body, [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, z[0]]]) for body in others]
        keepouts = [(h, hole_r) for h in holes] + [(point, pad_r) for point in points]
        guides = result["guides"] = screen_guides(
            contacts, study, support=trial, keepouts=keepouts, fit=fit, other_solids=moving)
        guides.pop("support")
        guides["other_parts"] = [part.name for i, part in enumerate(parts) if i not in indices]
        if not guides.get("seated_boundary_covered"):
            issues.append("guide_layout")
            return result
    top = rest.base_thickness_mm + rest.pad_height_mm
    dz = top + z[0]
    result["process_z_offset_mm"] = dz + board.stack.height_mm
    shape = _reference(rest, result)
    volumes = [_common(shape, _mounted(body, [[1, 0, 0, -ox], [0, 1, 0, -oy], [0, 0, 1, dz]]))
               for body in bodies]
    result["product_overlap_mm3"] = volumes
    if any(volumes):
        issues.append("rest_collision")
    if rest.guides and not issues:
        # A half-turn about the common datum permutes the four posts.
        # Test the whole rest as well: the support triangle is asymmetric.
        reverse = [[-1, 0, 0, ox], [0, -1, 0, oy], [0, 0, 1, dz]]
        overlaps = [_common(shape, _mounted(body, reverse)) for body in bodies]
        reversed_areas = [a for check in guides["half_turn_by_variant"] for a in check["pad_areas_mm2"]]
        guides["reverse_loading"] = dict(
            part_names=[part.name for part in parts], overlap_mm3=overlaps,
            nominal_collision_free=not any(overlaps),
            partial_contact=any(a < math.pi*rest.pad_diameter_mm**2/4-1e-6 for a in reversed_areas),
            orientation_verified=False)
    return result


def rest_job(request, info):
    board = request.board
    rest = board.product_row.rest
    a, b = info["size_xy_mm"]
    pads = info["support"]["plate_xy_mm"]
    features = [dict(feature="boss", name=f"Pad{i}", face="top", height="PadH",
                     profile=dict(shape="circle", diameter="PadD", center=point))
                for i, point in enumerate(pads, 1)]
    parameters = dict(Length=a, Width=b, BaseT=rest.base_thickness_mm, PassD=rest.passage_mm,
                      PadH=rest.pad_height_mm, PadD=rest.pad_diameter_mm)
    notes = ["三处凸台试验承托，禁止投产。", "两通孔仅供避让，未设计固定。"]
    if rest.transport:
        notes.append("支点按带件退出试排，制停及接触应力待核。")
    if g := rest.guides:
        parameters.update(GuideD=g.guide_diameter_mm, GuideH=rest.pad_height_mm+g.projection_above_support_mm)
        features.extend(dict(feature="boss", name=f"Guide{i}", face="top", height="GuideH",
                             profile=dict(shape="circle", diameter="GuideD", center=point))
                        for i, point in enumerate(info["guides"]["guide_xy_mm"], 1))
        notes.append("四处导向柱仅试排，未验证夹紧及防反。")
    features.append(dict(feature="hole", name="Passages", face="top", type="simple",
                         depth="through", size="PassD", positions=info["passages_xy_mm"]))
    for i, pin in enumerate(info.get("registration", {}).get("pins", ()), 1):
        parameters[f"SocketD{i}"] = pin["bore_mm"]
        features.append(dict(feature="hole", name=f"Socket{i}", face="top", type="simple",
                             depth="through", size=f"SocketD{i}", positions=[pin["rest_xy_mm"]]))
    if "registration" in info:
        notes[1] = f"两处Φ{rest.passage_mm:g}孔仅供避让，未设计固定。"
        notes.append("两定位孔配判向板，配合公差待核。")
    part = PartSpec(name="StationRest", part_no=rest.part_no, title="三点承托试件", material=rest.material,
                    surface_treatment=rest.surface_treatment,
                    parameters=parameters,
                    base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                              thickness="BaseT"), features=features)
    drawing = DrawingSpec(model=part.name, sheet="A3", scale=2, sections="none",
                          views=[dict(type=v) for v in ("front", "top")],
                          title_block=dict(Project=request.project, revision=request.revision, designer="AI",
                                           Quantity=str(board.active), QuantityLayout="GBAboveDescription"),
                          notes=notes).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=drawing.planning_payload()), summarize(
        check_part(resolve_part(part)))

"""Replace outboard fasteners by a floor-mounted pair on a measured stepped support."""
import math

from pydantic import Field, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Digest, Label
from .feed_drive import FeedDrive, screen_feed_drive
from .feed_index import _scene
from .feed_loss import FeedLoss, screen_feed_loss
from .feed_seat import FeedSeat, trial_feed_seat
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Length
from .learn.step_pair import _bounds, _common, _mounted, _volume
from .rules import check_part, summarize


class SocketOption(Strict):
    code: Label
    file: str = Field(min_length=1, max_length=2048)
    sha256: Digest
    full_start_mm: Length = Field(description="头下到第一完整外牙的最大距离")
    tip_loss_mm: Length = Field(description="末端不完整牙长度上限，含倒角")


class GuideTrial(Strict):
    overhang_mm: Length = Field(description="从销尖到导套前端的试算距离，假设该端能承受径向载荷")
    outside_mm: Length
    length_mm: Length


class FeedJoint(Strict):
    basis: Label = Field(description="阶梯支架截面、孔距、材料假设、误差与有效牙依据")
    feed: FeedSeat
    floor_pitch_mm: Length = Field(description="替代原外侧四孔的槽底两孔中心距")
    stand_no: Label
    assembly_no: Label
    stand_material: Label
    rise_mm: Length = Field(description="从安装面沿负 X 到支承板侧降台的距离")
    step_mm: Length = Field(description="背部从正 Y 侧减薄的厚度")
    bevel_mm: Length = Field(description="远端两角的等边倒角")
    thread: str = Field(pattern=r"^M[1-9][0-9]?(?:\.[0-9]+)?$")
    tap_mm: Length
    pilot_mm: Length
    point_deg: float = Field(strict=True, gt=0., lt=180., allow_inf_nan=False)
    wall_mm: Length
    entry_loss_mm: Length
    runout_mm: Length
    min_engagement_mm: Length
    axial_stack_mm: Length = Field(description="单侧最坏轴向误差总量，含板厚、槽深、沉深、攻牙与螺钉长度")
    radial_stack_mm: Length = Field(description="孔轴偏心、尺寸及安装径向误差合计")
    tool_diameter_mm: Length = Field(description="工作端以外的工具最大旋转包络直径")
    tool_neck_mm: Length = Field(description="螺钉头顶到工具大径起点的可用距离")
    tool_reach_mm: Length
    drive: FeedDrive | None = None
    loss: FeedLoss | None = None
    guides: list[GuideTrial] = Field(default_factory=list, max_length=6)
    screws: list[SocketOption] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def valid(self):
        f = self.feed
        if self.loss is not None and self.drive is None:
            raise ValueError("loss analysis requires a drive")
        if self.guides and self.drive is None:
            raise ValueError("guide comparison requires a registered load case")
        if not f.indexing or len({v.casefold() for v in (self.stand_no, f.part_no, self.assembly_no)}) < 3:
            raise ValueError("need indexed feed and distinct pedestal identity")
        if (self.tap_mm >= self.pilot_mm or self.entry_loss_mm+self.runout_mm >= self.tap_mm
                or self.tool_neck_mm >= self.tool_reach_mm or self.axial_stack_mm < f.depth_error_mm
                or len({v.code for v in self.screws}) != len(self.screws)
                or len({v.sha256 for v in self.screws}) != len(self.screws)):
            raise ValueError("invalid thread, axial budget, tool or duplicate screw")
        if min((f.length_mm-self.floor_pitch_mm-f.recess_mm)/2, self.floor_pitch_mm-f.recess_mm,
               f.thickness_mm-f.depth_mm-f.recess_depth_mm-self.axial_stack_mm) < f.min_web_mm:
            raise ValueError("insufficient floor material at mounting pair")
        return self


def _stand_part(length, height, width, rise, relief, bevel, centers, name, material, size, tap, pilot, angle):
    return PartSpec(name="FeedPedestal", title="阶梯支承立板", part_no=name, material=material,
        surface_treatment="试算待核",
        parameters=dict(Length=length,Height=height,Width=width,Rise=rise,Step=relief,
                        Bevel=bevel,Tap=tap,Pilot=pilot,Angle=angle,Station1=centers[0],Station2=centers[1]),
        base=dict(type="extrude",thickness="Length",profile=dict(shape="polygon",points=[
            ["-Height/2","-Width/2"],["Height/2","-Width/2"],["Height/2","Width/2"],
            ["Height/2-Rise","Width/2"],["Height/2-Rise","Width/2-Step"],["-Height/2","Width/2-Step"]])),
        features=[dict(feature="hole",type="tapped",name="Taps",face="right",size=size,
                       depth="Pilot",thread_depth="Tap",drill_point_angle="Angle",
                       positions=[[0,"Station1"],[0,"Station2"]]),
                  dict(feature="chamfer", name="Ends",edges="points",size="Bevel",
                       points=[["-Height/2","-Step/2",0],["-Height/2","-Step/2","Length"]])],
        references=[dict(name="CS_Mount",origin=["Height/2",0,0])])


def _blank(part):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    from .learn.channel_export import _finish

    polygon = BRepBuilderAPI_MakePolygon()
    for x, y in part.profile.outline:
        polygon.Add(gp_Pnt(x, y, 0.))
    polygon.Close()
    face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    raw = BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., part.thickness)).Shape()
    return _finish(raw, part.finishes[0])


def _drill(part, shape, envelope=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .learn.channel_export import _solid
    from .learn.step_access import _cylinder

    h, = part.holes
    axis = (-1., 0., 0.)
    for site in h.instances:
        x, y, z = site.xyz
        cylinder = _cylinder(site.xyz, axis, h.drill/2, -1., h.depth)
        shape = _solid(BRepAlgoAPI_Cut(shape, cylinder).Shape())
        frame = gp_Ax2(gp_Pnt(x-h.depth, y, z), gp_Dir(*axis))
        tip = BRepPrimAPI_MakeCone(frame, h.drill/2, 0., h.drill_point_depth).Shape()
        shape = _solid(BRepAlgoAPI_Cut(shape, tip).Shape())
        if envelope:
            relief = _cylinder(site.xyz, axis, h.nominal/2, -1., h.thread_depth)
            shape = _solid(BRepAlgoAPI_Cut(shape, relief).Shape())
    return shape


def _pedestal(q, source):
    from .ir.assembly_resolve import translate
    from .learn.step_change import _difference

    f = q.feed
    lo, hi = _bounds(source)
    h, w, length = [round(b-a, 8) for a, b in zip(lo, hi)]
    x, y, z = f.support_center_mm
    if abs(x-f.thickness_mm-hi[0]) > 1e-6 or abs(y-(lo[1]+hi[1])/2) > 1e-6:
        raise ValueError("support must contact and center the seat")
    stations = [round(z-lo[2]+sign*q.floor_pitch_mm/2, 8) for sign in (-1, 1)]
    if not (0 < q.step_mm < w and q.bevel_mm < min(h-q.rise_mm, length/2)):
        raise ValueError("invalid pedestal step or bevel")
    spec = _stand_part(length, h, w, q.rise_mm, q.step_mm, q.bevel_mm, stations,
                       q.stand_no, q.stand_material, q.thread, q.tap_mm, q.pilot_mm, q.point_deg)
    part = resolve_part(spec)
    hole, = part.holes
    wall = min(w/2, stations[0], length-stations[1], q.floor_pitch_mm/2)-hole.nominal/2
    bottom = q.rise_mm-q.pilot_mm-hole.drill_point_depth
    if min(wall-q.radial_stack_mm, bottom-q.axial_stack_mm) < q.wall_mm:
        raise ValueError("insufficient side or bottom stock for the new tapped holes")
    pose = translate(hi[0]-h/2, y, lo[2])
    blank = _blank(part)
    if not _difference(source, _mounted(blank, pose[:3]))["same_solid"]:
        raise ValueError("measured stand differs from the reconstructed blank")
    pilot = _drill(part, blank)
    if not math.isclose(_volume(pilot), part.volume_mm3, abs_tol=1e-5):
        raise ValueError("blind pilot or chamfer volume changed")
    assembly = _mounted(_drill(part, blank, True), pose[:3])
    drawing = DrawingSpec(model=part.name, sheet="A3", part_left_reserve_mm=25, scale="auto",
        views=[dict(type=k) for k in ("top", "front", "right", "iso")],
        title_block=dict(Project=f.project, revision=f.revision, designer="AI", Quantity="1"),
        notes=["仅供改型试算，原件禁止改孔。", "材料、支架受力及攻牙深度待核。"]).for_ai()
    plan = plan_part_drawing(drawing, part, frame_left_mm=25)
    report = dict(spec=dict(part=spec.model_dump(mode="json"), drawing=drawing.planning_payload()),
                  rules=summarize(check_part(part)+check_drawing(plan)), source_matches=True,
                  side_wall_mm=wall, bottom_to_step_mm=bottom, stations_mm=stations,
                  pilot_diameter_mm=hole.drill, point_mm=hole.drill_point_depth, pose_mm=pose,
                  pilot=_scene({"Pedestal": pilot}))
    return report, assembly, hole

def _margins(q, option, profile, hole, web):
    f = q.feed
    e, radial = q.axial_stack_mm, q.radial_stack_mm
    length = profile["length_mm"]
    into = length-web
    first = max(q.entry_loss_mm, option.full_start_mm-web+e)
    last = min(q.tap_mm-q.runout_mm, into-option.tip_loss_mm-e)
    if option.tip_loss_mm+1e-6 < profile["tip_chamfer_mm"]:
        raise ValueError("external thread cannot include the measured tip chamfer")
    margins = dict(shank_mm=(f.through_mm-hole.nominal)/2-radial,
                   head_mm=(f.recess_mm-profile["head_diameter_mm"])/2-radial,
                   bearing_mm=(profile["head_diameter_mm"]-f.through_mm)/2-radial,
                   sunk_mm=f.recess_depth_mm-profile["head_height_mm"]-e,
                   tap_mm=q.tap_mm-q.runout_mm-into-e, pilot_mm=q.pilot_mm-into-e,
                   engagement_mm=last-first-q.min_engagement_mm)
    issues = [k for k, value in margins.items() if value <= 1e-6]
    if abs(hole.nominal-profile["shank_mm"]) > 1e-6:
        issues.append("shank_diameter")
    return dict(issues=issues, underhead_stack_mm=web, insertion_mm=into, margins=margins,
                full_thread_lower_mm=max(0., last-first), thread_verified=False)


def _objects(layout):
    import base64
    from hashlib import sha256

    from .learn.body_motion import _match
    from .learn.step_leaf import _measure

    raw = base64.b64decode(layout["step_base64"], validate=True)
    if sha256(raw).hexdigest() != layout["sha256"]:
        raise ValueError("scene digest mismatch")
    solids = []
    _measure(layout["solid_count"], raw, _capture=solids)
    order = _match(solids, [tuple(a+b) for a, b in layout["bounds_mm"].values()])
    return {name: solids[i] for name, i in zip(layout["bounds_mm"], order, strict=True)}


def _tool(q, origin, profile, objects):
    from .learn.step_access import _cylinder

    # Envelope starts at the exposed head. Socket engagement is a separate check.
    h = profile["head_height_mm"]
    start = h-q.axial_stack_mm
    middle = start+q.tool_neck_mm
    end = h+q.tool_reach_mm
    radius = max(profile["head_diameter_mm"], q.tool_diameter_mm)/2
    if start <= 0:
        raise ValueError("invalid tool start after axial error")
    probes = [_cylinder(origin, (1., 0., 0.), r+q.radial_stack_mm, a, b)
              for a, b, r in ((start, middle, profile["head_diameter_mm"]/2), (middle, end, radius))]
    hits = {}
    for name, body in objects.items():
        volume = sum(_common(body, probe) for probe in probes)
        if volume:
            hits[name] = volume
    return hits


def _fit(q, option, hole, objects, mounts, load):
    from .learn.feed_bearing import _patches
    from .learn.socket_cap import measure_socket_cap

    raw = load(option)
    profile = measure_socket_cap(raw)
    bolt = _mounted(raw, profile["frame"])
    x, y, z = q.feed.support_center_mm
    sites, screws = [], {}
    row = _margins(q, option, profile, hole, mounts[0]["web_mm"])
    row.update(code=option.code, profile=profile, sites=sites)
    for n, m in enumerate(mounts, 1):
        a, b = m["center_mm"]
        origin = (x-q.feed.thickness_mm+m["web_mm"], y-b, z+a)
        screw = _mounted(bolt, [[0., 0., -1., origin[0]], [1., 0., 0., origin[1]], [0., -1., 0., origin[2]]])
        screws[f"Screw{n}"] = screw
        area = sum(v for _, _, v in _patches(screw, objects["Plate"]))
        target = math.pi/4*(profile["head_diameter_mm"]**2-m["clearance_mm"]**2)
        if not math.isclose(area, target, abs_tol=1e-5, rel_tol=1e-6):
            row["issues"].append("head_seat")
        overlaps = {key: v for key, obj in objects.items() if (v := _common(screw, obj))}
        if overlaps:
            row["issues"].append("installed_overlap")
        sites.append(dict(underhead_mm=origin, bearing_mm2=area, overlaps_mm3=overlaps))
    if _common(*screws.values()):
        row["issues"].append("pair_interference")
    for n, site in enumerate(sites, 1):
        others = dict(objects, **{k: v for k, v in screws.items() if k != f"Screw{n}"})
        hits = _tool(q, site["underhead_mm"], profile, others)
        site["tool_overlap_mm3"] = hits
        if set(hits)-{"Product"}:
            row["issues"].append("tool_obstruction")
    row["issues"] = sorted(set(row["issues"]))
    return row, screws


def _guides(q, idx, objects):
    from .learn.step_access import _cylinder
    from .learn.translation import check_translation

    feed, drive = q.feed, q.drive
    index = feed.indexing
    row = idx["trials"][idx["trial_index"]]
    # Scene is at lift start. Check reverse slide back to pickup position
    # as well as the loaded lift. Guides are stationary bounding cylinders.
    points = [(0., 0., -row["advance_mm"]), (0., 0., 0.), (feed.lift_mm, 0., 0.)]
    out = []
    for g in q.guides:
        for i, gate in enumerate(idx["gates"]):
            if gate["issues"] or row["gate_paths"][str(i)]["status"] != "clear":
                continue
            pin = index.pins[i]
            problems = []
            trial = dict(gate_index=i, guide=g.model_dump(mode="json"), issues=problems)
            out.append(trial)
            start = index.pin_tip_x_mm+g.overhang_mm
            e = index.pin_error_mm
            if (g.outside_mm <= pin.diameter_mm+2*e or g.outside_mm+2*e >= 2*pin.half_pitch_mm
                    or g.overhang_mm < index.retract_mm+e
                    or g.overhang_mm+g.length_mm+e > index.pin_length_mm):
                problems.append("guide_span")
                continue
            shells = {str(sign): _cylinder((start, feed.support_center_mm[1]+sign*pin.half_pitch_mm, pin.z_mm),
                                          (1., 0., 0.), g.outside_mm/2+e, -e, g.length_mm+e)
                      for sign in (-1, 1)}
            fixed = {k: v for k, v in objects.items() if k not in ("PinL", "PinR", "Product")}
            if check_translation(shells, fixed, [(0., 0., 0.)]*2, index.running_gap_mm, 96)["status"] != "clear":
                problems.append("fixed_obstacle")
            check = trial["product_path"] = check_translation({"Product": objects["Product"]}, shells, points,
                                                              index.running_gap_mm, 160)
            if check["status"] != "clear":
                problems.append("pickup_path")
            # Include guide position tolerance in the lever arm.
            case = drive.model_copy(update={"overhang_mm": g.overhang_mm+e})
            trial["load"] = screen_feed_drive(case, index, gate)
            problems.extend(trial["load"]["issues"])
    return out


def _support_bundle(q, result, post, hole):
    """Part and drawing inputs for independent SW queue preflight, in post coordinates."""
    from .ir.assembly import AssemblySpec

    f = q.feed
    plate = result["trial"]
    mount = plate["plate"]["mount_readback"][0]
    base = post["pose_mm"]
    sites = [dict(tap="Post", plate="Deck", entry_mm=i.xyz, inward=[-1, 0, 0],
                  drill_diameter_mm=hole.drill, drill_depth_mm=hole.depth,
                  clearance_diameter_mm=mount["clearance_mm"], web_mm=mount["web_mm"],
                  seat_diameter_mm=mount["recess_mm"], seat_depth_mm=mount["recess_depth_mm"])
             for i in hole.instances]
    placement = dict(align="CS_Mount", to="Post.CS_Mount",
                     offset=[0., 0., f.support_center_mm[2]-base[2][3]],
                     rotate=[180., -90., 0.], mode="offset_csys")
    assembly = AssemblySpec(name="FeedSupport", part_no=q.assembly_no, title="双销分料支承试装",
        components=[dict(id="Post", source="part:FeedPedestal", place=dict(mode="fixed")),
                    dict(id="Deck", source="part:FeedSeat", place=placement)], mounting_sites=sites)
    drawing = DrawingSpec(model=assembly.name, sheet="A3", scale=1.,
        views=[dict(type=k) for k in ("front", "top", "left", "iso")],
        title_block=dict(Project=f.project, revision=f.revision, designer="AI"),
        notes=["仅供独立试装，禁止投产。", "仅两件，不含紧固件和周边机构。"]).for_ai()
    # Require both sites from the deck drawing independently of the tap locations.
    required = [dict(sites[0], entry_mm=[f.support_center_mm[0]-f.thickness_mm-base[0][3],
                    f.support_center_mm[1]-base[1][3]-v["center_mm"][1],
                    f.support_center_mm[2]-base[2][3]+v["center_mm"][0]])
                for v in plate["plate"]["mount_readback"]]
    return dict(jobs=[plate["spec"], post["spec"]], assembly=assembly.model_dump(mode="json"),
                assembly_drawing=drawing.planning_payload(), required_mounting_sites=required,
                quantity_per_assembly=True)


def inspect_joint(q, result, load):
    from .learn.feed_bearing import inspect_bearing
    from .learn.tripod import _centroid

    idx = result.get("indexing", {})
    report = dict(status="hold", request=q.model_dump(mode="json"), seat=result, candidates=[],
                  pending=["supplier_and_revision", "pedestal_material", "thread_form_and_strength",
                           "preload_and_vibration", "remove_product", "sensor_routing", "tool_engagement",
                           "full_assembly", "cost", "drive_and_control", "native_delivery"],
                  preferred=[], jobs=[], motion_authorized=False, production_release=False,
                  purchase_authorized=False, native_verified=False)
    if "layout" not in idx or idx["issues"]:
        return dict(report, reason="indexed_scene_unavailable")
    bodies = _objects(idx["layout"])
    pedestal, bodies["Stand"], hole = _pedestal(q, bodies["Stand"])
    report["pedestal"] = pedestal
    if not pedestal["rules"]["passed"]:
        return dict(report, reason="stand_rules")
    plate = bodies["Plate"]
    bearing = inspect_bearing(plate, bodies["Stand"], _centroid(plate), (0., 0.))
    report["bearing"] = bearing
    if not bearing["supported"]:
        return dict(report, reason="installed_support")
    mounts = result["trial"]["plate"]["mount_readback"]
    axes = sorted((pt.xyz[1]+pedestal["pose_mm"][1][3], pt.xyz[2]+pedestal["pose_mm"][2][3])
                  for pt in hole.instances)
    _, y, z = q.feed.support_center_mm
    seat_axes = sorted((y-b, z+a) for a, b in (m["center_mm"] for m in mounts))
    if len(mounts) != 2 or any(math.dist(a, b) > 1e-6 for a, b in zip(axes, seat_axes, strict=True)):
        raise ValueError("seat and pedestal axes do not match")
    report.update(axes_yz_mm=seat_axes, thread_representation="major_diameter_to_tap_depth_for_fit_only",
                  preflight_input=_support_bundle(q, result, pedestal, hole))
    for screw in q.screws:
        row, installed = _fit(q, screw, hole, bodies, mounts, load)
        report["candidates"].append(row)
        if not row["issues"]:
            row["layout"] = _scene(dict(bodies, **installed))
    if q.drive:
        report["guide_trials"] = _guides(q, idx, bodies)
        paths = idx["trials"][idx["trial_index"]]["gate_paths"]
        report["drive_trials"] = {str(i): screen_feed_drive(q.drive, q.feed.indexing, gate)
                                  for i, gate in enumerate(idx["gates"]) if not gate["issues"]
                                  and paths[str(i)]["status"] == "clear"}
        if q.loss is not None:
            report["loss_trials"] = {
                key: screen_feed_loss(q.loss, q.drive, q.feed.indexing, idx["gates"][int(key)])
                for key in report["drive_trials"]
            }
    return report


def trial_feed_joint(q, product, load):
    result = trial_feed_seat(q.feed, product, load, floor_pitch=q.floor_pitch_mm)
    return inspect_joint(q, result, load)

"""Underframe Y-axis with a rigid return arm and a separate whole-axis Z lift."""
from copy import deepcopy
from decimal import Decimal
import math
from typing import Literal

from pydantic import Field, model_validator

from .arm_flexure import ArmStudy
from .bridge_stock import BridgeStock
from .drawing_delivery import Digest, Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .opposed_pilots import opposed_part
from .post_screws import PostScrews, select_post_screws
from .receiver_moments import ReceiverMoments
from .row_payload import _check_density, _mass
from .rules import check_part, summarize
from .standards import clearance, counterbore, tap_drill
from .tray_mount import TrayMount


class BridgeExport(Strict):
    file: Label
    sha256: Digest
    configuration: Label
    native_sha256: Digest


class BridgeInterference(Strict):
    file: Label
    sha256: Digest


class SocketReview(Strict):
    file: Label
    sha256: Digest


class BridgeCapture(Strict):
    socket_review: SocketReview | None = Field(None, description="目录承托螺钉试装回读需交回 cad_prepare_review 的完整证据文件和摘要")
    interference: BridgeInterference | None = None
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    parts: dict[Label, BridgeExport]


class TandemSlide(Strict):
    """Two identical mounting patterns, travel shortened by the added centre spacing."""
    nominal_stroke_mm: Distance
    center_pitch_mm: Distance
    platform_length_mm: Distance


class ReceiverBridge(Strict):
    stock_search: BridgeStock | None = None
    tray_mount: TrayMount | None = None
    post_screws: PostScrews | None = None
    flexure: ArmStudy | None = None
    tandem: TandemSlide | None = None
    capture: BridgeCapture | None = None
    moments: ReceiverMoments | None = None
    basis: Label
    assembly_no: Label
    shoe_no: Label
    post_no: Label
    arm_no: Label
    material: Label
    density_upper_kg_m3: Distance
    hardware_upper_kg: Distance
    slide_thread: Literal["M3", "M4", "M5", "M6"]
    slide_pitch_xy_mm: tuple[Distance, Distance]
    post_thread: Literal["M3", "M4", "M5", "M6"]
    post_pitch_mm: Distance | None = None
    post_row_pitch_mm: Distance | None = None
    post_width_mm: Distance | None = None
    post_thickness_mm: Distance | None = None
    thread_depth_mm: Distance
    pilot_depth_mm: Distance
    shoe_width_mm: Distance
    shoe_thickness_mm: Distance
    arm_width_mm: Distance | None = None
    arm_thickness_mm: Distance | None = None
    reach_step_mm: Distance
    edge_margin_mm: Distance
    tool_radius_mm: Distance
    gap_mm: Distance
    below_increment_mm: Distance | None = None
    max_below_mm: Distance | None = None
    post_offset_mm: Distance

    @property
    def post_rows(self):
        d = self.post_row_pitch_mm
        return (-d/2, d/2) if d is not None else (0.,)

    @property
    def thread(self):
        return self.post_thread

    @model_validator(mode="after")
    def interface(self):
        if (self.below_increment_mm is None) != (self.max_below_mm is None):
            raise ValueError("provide both increment and limit for an underframe drop search")
        if self.thread_depth_mm >= self.pilot_depth_mm:
            raise ValueError("provide straight pilot beyond the tapped depth")
        if len({self.shoe_no, self.arm_no, self.post_no, self.assembly_no}) != 4:
            raise ValueError("distinct bridge part numbers required")
        if self.post_screws:
            s = self.post_screws
            if s.preload and not self.moments:
                raise ValueError("post preload requires station loads and moments")
            seat, envelope = counterbore(self.post_thread)
            if (s.thread != self.post_thread or s.head_diameter_mm+2*s.radial_allowance_mm >= seat
                    or s.head_height_mm+s.recess_allowance_mm > envelope+1e-9):
                raise ValueError("post screw family must fit the existing bridge sweep envelope")
        if self.capture and bool(self.capture.socket_review) != bool(self.tray_mount and self.tray_mount.catalog):
            raise ValueError("supply socket review evidence exactly for a catalog tray capture")
        if self.tray_mount:
            if (plane := self.tray_mount.plane_clearance) and plane.required_mm < self.gap_mm:
                raise ValueError("tray head clearance cannot relax the bridge gap")
            post = self.post_screws
            if not (post and post.preload and post.solid and self.flexure):
                raise ValueError("tray attachment needs a solid post trial, preload and flexure")
            codes = {o.code.casefold() for o in post.options}
            if any(o.code.casefold() in codes for o in self.tray_mount.screws.options):
                raise ValueError("use a distinct catalogue range for tray screws")
        fixed = (self.arm_width_mm, self.arm_thickness_mm, self.post_pitch_mm,
                 self.post_width_mm, self.post_thickness_mm)
        if self.stock_search:
            if any(v is not None for v in (*fixed, self.post_row_pitch_mm)):
                raise ValueError("do not mix fixed arm/post stock or pitch with a stock search")
            self.stock_search.validate_for(self)
        elif None in fixed:
            raise ValueError("provide fixed arm/post stock and pitch or a stock search")
        if self.flexure and not self.moments:
            raise ValueError("arm flexure requires the station load and moment study")
        if self.tandem:
            if not self.moments:
                raise ValueError("tandem bridge needs an independent moment and reach study")
            minimum = self.slide_pitch_xy_mm[1]+clearance(self.slide_thread)
            if not minimum < self.tandem.platform_length_mm < self.tandem.center_pitch_mm:
                raise ValueError("tandem slide requires separate platforms covering both hole rows")
        _check_density(self.material, self.density_upper_kg_m3)
        return self


def bridge_layout(cfg, bank, report, rows, travel, tray_size, times):
    spec = cfg.bridge
    issues = []
    info = dict(issues=issues, installation_verified=False, lift_verified=False, production_release=False)
    rest = report["product_row"]["options"][report["product_row"]["selected"]]["rest"]
    holes = sorted(rest["passages_xy_mm"])
    if (len(holes) != 2 or any(x != 0 for x, y in holes) or holes[0][1] != -holes[1][1]
            or holes[1][1] <= 0 or rest["rotation_deg"] != 0):
        issues.append("bridge_rest_pattern")
        return info
    if any(row["pick_path"]["gap_mm"] > spec.gap_mm for row in rows):
        issues.append("bridge_clearance")
    sign = 1 if travel > 0 else -1
    # Even after the deepest insertion overrun the upright must remain
    # outside the board. Its long arm returns toward the receiver centre.
    overrun = max(t["stop"]["insert"]["overrun_mm"] for t in times)
    edge = report["board"]["width_mm"]/2
    half = spec.post_thickness_mm/2
    reach = math.ceil((edge+half+spec.gap_mm+overrun)/spec.reach_step_mm)*spec.reach_step_mm
    slide = reach-spec.post_offset_mm
    x, y = (v/2 for v in spec.slide_pitch_xy_mm)
    pad = spec.post_pitch_mm/2
    cb, depth = counterbore(spec.post_thread)
    access = max(spec.tool_radius_mm, counterbore(spec.slide_thread)[0]/2)
    tail = half+spec.edge_margin_mm
    spread = spec.tandem.center_pitch_mm/2 if spec.tandem else 0.
    if spec.tandem:
        if (Decimal(str(spec.tandem.nominal_stroke_mm))-Decimal(str(spec.tandem.center_pitch_mm))
                != Decimal(str(cfg.stroke_mm))):
            raise ValueError("tandem effective stroke must subtract the carriage spacing")
        if cfg.nose_mm < spread+spec.tandem.platform_length_mm/2:
            issues.append("bridge_tandem_end")
    shoe_start = slide-spread-y-spec.edge_margin_mm
    post_end = reach+tail
    arm_start = -holes[1][1]-spec.edge_margin_mm
    stock = [spec.shoe_width_mm, post_end-shoe_start, spec.shoe_thickness_mm]
    arm = [spec.arm_width_mm, post_end-arm_start, spec.arm_thickness_mm]
    # The mounting head nearest the nose may pass below the lower board.
    # Never round a strict gap down to a grid point or relax the Y motion.
    below = cfg.below_mm
    minimum = spec.gap_mm+stock[2]+counterbore(spec.slide_thread)[1]-(cfg.height_mm-cfg.carriage_top_mm)
    if spec.below_increment_mm:
        if cfg.below_mm > spec.max_below_mm:
            raise ValueError("receiver bank already exceeds the permitted drop")
        delta = max(0., minimum+1e-6-below)
        proposed = below+math.ceil(delta/spec.below_increment_mm)*spec.below_increment_mm
        if proposed > spec.max_below_mm:
            issues.append("bridge_drop_limit")
        else:
            below = proposed
    info.update(initial_below_mm=cfg.below_mm, applied_below_mm=below,
                required_below_exclusive_mm=minimum,
                initial_head_gap_mm=cfg.below_mm-minimum+spec.gap_mm)
    roof = report["drive"]["traverse"]["transfer"]["handoff"]["stack_base_z_mm"]-below
    z = roof-cfg.height_mm+cfg.carriage_top_mm
    height = -tray_size-z-stock[2]-arm[2]
    post = [spec.post_width_mm, spec.post_thickness_mm, height]
    if (slide <= 0 or spec.post_offset_mm-spread-y-half <= access or stock[0]/2-x <= access
            or spec.edge_margin_mm <= max(access, cb/2) or spec.post_thickness_mm <= cb
            or min(stock[0], arm[0], post[0])/2-pad <= cb/2 or pad*2 <= cb
            or stock[2] <= depth or height <= 2*(spec.pilot_depth_mm+tap_drill(spec.post_thread)/2)
            or min(stock[0], arm[0]) < post[0]):
        issues.append("bridge_interface")
    if spec.post_row_pitch_mm is not None:
        step = spec.post_row_pitch_mm
        if (step <= cb or step+cb >= spec.post_thickness_mm
                or reach-step/2-holes[1][1] <= cb/2+spec.edge_margin_mm):
            issues.append("bridge_post_rows")
        info["post_row_pitch_mm"] = step
    if max(stock[0], arm[0], post[0]) > bank.width_mm:
        issues.append("bridge_width")
    info.update(sign=sign, reach_mm=reach, slide_offset_y_mm=sign*slide, shoe_size_mm=stock,
                arm_size_mm=arm, post_size_mm=post, shoe_top_z_mm=z+stock[2], slide_z_mm=z,
                tray_bottom_z_mm=-tray_size, post_edge_gap_mm=reach-half-overrun-edge,
                shoe_y_mm=sign*(shoe_start+post_end)/2, arm_y_mm=sign*(arm_start+post_end)/2,
                post_y_mm=sign*reach, tray_pitch_mm=2*holes[1][1])
    if not issues:
        mass = sum(_mass(math.prod(size), spec.density_upper_kg_m3, 0) for size in (stock, post, arm))
        info.update(blank_upper_kg=float(mass), with_hardware_kg=float(mass+Decimal(str(spec.hardware_upper_kg))))
        if mass+Decimal(str(spec.hardware_upper_kg)) > Decimal(str(cfg.additional_upper_kg)):
            issues.append("bridge_mass_budget")
    if not issues and spec.post_screws:
        pair = info["post_screws"] = select_post_screws(spec, info, len(rows)*bank.cells)
        issues.extend(pair["issues"])
    return info


def _plate(name, number, title, size, spec, features):
    return PartSpec(name=name, part_no=number, title=title, material=spec.material,
                    parameters=dict(Length=size[0], Width=size[1], Thick=size[2]),
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="rect", width="Length", height="Width")), features=features)


def bridge_jobs(request, report, spec, layout):
    """Single bridge subassembly. All coordinates are relative to the slide top in Z."""
    h = layout
    x, y = (v/2 for v in spec.slide_pitch_xy_mm)
    pitch = spec.post_pitch_mm
    post_y = h["post_y_mm"]
    seat, depth = counterbore(spec.post_thread)

    choice = h.get("post_screws", {}).get("selected")
    if spec.post_screws:
        if spec.post_screws.preload and not h.get("post_loads"):
            raise ValueError("post process and load screening required before drawing")
        if not choice:
            raise ValueError("no screened screw pair for bridge")
        depth = choice["depth_mm"]

    def pair(dy):
        return [[x, dy+shift] for shift in spec.post_rows for x in (-pitch/2, pitch/2)]

    # Shoe flips about X so the recessed pair faces the carriage.
    spread = spec.tandem.center_pitch_mm/2 if spec.tandem else 0.
    centers = (-spread, spread) if spread else (0.,)
    shoe = _plate("BridgeShoe", spec.shoe_no, "滑台转接底板", h["shoe_size_mm"], spec, [
        dict(feature="hole", name="Slide", face="top", type="simple", size=clearance(spec.slide_thread),
             positions=[[u, h["shoe_y_mm"]-h["slide_offset_y_mm"]+v+c]
                        for c in centers for u in (-x, x) for v in (-y, y)]),
        dict(feature="hole", name="PostSeat", face="top", type="counterbore", size=clearance(spec.post_thread),
             counterbore=dict(diameter=seat, depth=depth), positions=pair(h["shoe_y_mm"]-post_y))])
    height = h["post_size_mm"][2]
    profile = dict(width=spec.post_width_mm, thickness=spec.post_thickness_mm, pitch=pitch,
                   diameter=tap_drill(spec.post_thread), depth=spec.pilot_depth_mm, angle=118.,
                   row_pitch=spec.post_row_pitch_mm)
    post = opposed_part(height, profile, fit=spec, name="BridgePost", part_no=spec.post_no,
                        title="接料连接立板", material=spec.material)
    arm = _plate("BridgeArm", spec.arm_no, "接料悬臂板", h["arm_size_mm"], spec, [
        dict(feature="hole", name="Post", face="top", type="simple", size=clearance(spec.post_thread),
             positions=pair(post_y-h["arm_y_mm"])),
        dict(feature="hole", name="Tray", face="top", type="simple",
             size=request.board.product_row.rest.passage_mm,
             positions=[[0, k*h["tray_pitch_mm"]/2-h["arm_y_mm"]] for k in (-1, 1)])])
    if spec.tray_mount:
        if not h.get("tray_mount", {}).get("selected"):
            raise ValueError("no screened tray connection")
        arm = PartSpec(**{**arm.model_dump(mode="json"), "features": [
            *arm.features, dict(feature="hole", name="RestTaps", face="top", type="tapped", depth="through",
                                size=spec.tray_mount.screws.thread, positions=[
                                    [u, v-h["arm_y_mm"]] for u, v in h["tray_mount"]["sites_xy_mm"]])]})
    title = dict(Project=request.project, revision=request.revision, designer="AI")
    part_title = dict(title, Quantity="1", QuantityLayout="GBAboveDescription")
    jobs = []
    shoe_style = dict(hole_table=True, scale=1, part_left_reserve_mm=65)
    if spec.tandem:
        shoe_style.update(sheet="A2")
    for part, note, style in [
        (shoe, "沉孔面朝滑台，先装立板。", shoe_style),
        (post, "两端螺纹深度及强度待核。", dict(part_left_reserve_mm=40)),
        (arm, ("中列两孔避让，横排螺纹孔装承托。" if spec.tray_mount else "承托端仅核通孔，固定方式待核。"),
         dict(hole_table=False, sheet="A2", sections="none", scale=1, part_left_reserve_mm=65) if spec.tray_mount else dict(hole_table=True))]:
        checks = summarize(check_part(resolve_part(part)))
        if not checks["passed"]:
            raise ValueError(f"{part.name} failed bridge checks: {checks['findings']}")
        sheet = DrawingSpec(model=part.name, sheet=style.pop("sheet", "A3"), orientation="landscape", title_block=part_title,
                            notes=[note, "接口试排，禁止投产。"], **style).for_ai()
        jobs.append(dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()))
    tray, = [deepcopy(job) for job in report["jobs"] if job["part"]["name"] == "StationRest"]
    if spec.tray_mount:
        from .tray_mount import drill_tray

        drill_tray(tray, spec.tray_mount, h)
    if tray["part"]["part_no"] in (spec.shoe_no, spec.arm_no, spec.assembly_no, spec.post_no):
        raise ValueError("bridge identity conflicts with rest")
    tray["drawing"]["title_block"] = part_title
    jobs.append(tray)

    def fixed(name, pos, rotation=(0, 0, 0)):
        return dict(id=name, source="part:"+name, place=dict(mode="fixed", offset=pos, rotate=rotation))

    t = spec.shoe_thickness_mm
    asm = AssemblySpec(name="ReceiverBridge", title="下置接料连接试装", part_no=spec.assembly_no, components=[
        fixed(shoe.name, [0, h["shoe_y_mm"], t], [180, 0, 0]),
        fixed(post.name, [0, post_y-spec.post_thickness_mm/2, t+height/2], [0, -90, -90]),
        fixed(arm.name, [0, h["arm_y_mm"], t+height]),
        fixed("StationRest", [0, 0, t+height+h["arm_size_mm"][2]])])
    trial = {}
    if choice and spec.post_screws.solid:
        from .post_trial import socket_parts

        parts, instances = socket_parts(spec, h, choice)
        if spec.tray_mount:
            from .tray_mount import tray_hardware

            extra, bolts = tray_hardware(spec.tray_mount, h)
            parts.append(extra)
            instances.extend(bolts)
        numbers = [j["part"]["part_no"] for j in jobs]+[asm.part_no]+[part["part_no"] for part in parts]
        if len({v.strip().casefold() for v in numbers}) != len(numbers):
            raise ValueError("socket screw code conflicts with trial part number")
        asm = AssemblySpec(**{**asm.model_dump(mode="json"),
                              "components": [c.model_dump(mode="json") for c in asm.components]+instances})
        trial.update(standard_parts=parts, nominal_threads=True)
    sheet = DrawingSpec(model=asm.name, sheet="A2", sections="none", balloon_view="auto", title_block=title,
                        views=[dict(type=k) for k in ("front", "bottom", "left", "iso")],
                        notes=["单站接料连接试装，禁止投产。", "底板沉孔朝下，先装立板。",
                               "滑台、升降及紧固件未示。", "承托固定及悬臂刚度待核。"]).for_ai()
    if trial:
        sheet.notes[2] = "滑台、升降及滑台螺钉未示。"
        sheet.notes.append("公称杆径试装，螺纹重叠另核。")
    if spec.tray_mount:
        length = h["tray_mount"]["selected"]["length_mm"]
        sheet.notes[3] = "承托定位、防松及刚度待核。"
        if spec.tray_mount.fit:
            sheet.notes.append("复装复测三支点，定位精度待验。")
        sheet.notes.append(f"空载装承托，{spec.tray_mount.screws.thread}×{length:g}两件，头部沉入。")
        if source := spec.tray_mount.catalog:
            sheet.notes.append(f"承托螺钉目录材质{source.catalog_material}，表中为试装材料。")
        if plane := spec.tray_mount.plane_clearance:
            sheet.notes.append(f"试装头高{spec.tray_mount.screws.head_height_mm:g}，头顶至工件净距须大于{plane.required_mm:g}。")
    if spec.flexure:
        sheet.notes.append("固定底板后安装悬臂和承托。")
    if choice:
        low, high = choice["bottom"]["length_mm"], choice["top"]["length_mm"]
        sheet.notes.extend([f"试配{spec.post_thread}，底板端长{low:g}，悬臂端长{high:g}。",
                            ("两端各四件，分盒核长后装配。" if spec.post_row_pitch_mm else
                             "两端各两件，分盒核长后装配。")])
    if spec.tandem:
        sheet.notes.append(f"两组安装孔各{2*x:g}×{2*y:g}，组距{2*spread:g}。")
    return dict(**trial, jobs=jobs, assembly=asm.model_dump(mode="json"), assembly_drawing=sheet.planning_payload(),
                production_release=False, purchase_authorized=False)


def bridge_sweep(spec, h, rows, load, travel, lower, upper):
    """Conservative box unions per station, including independent stop branches.

    During transfer the workpiece is held up, fingers move in X above
    the arm. During all other phases the assembly stays at the park end.
    The two top faces that actually mate are internal to the rigid group.
    """
    from .handoff_sweep import _placed
    from .learn.step_pair import _bounds
    from .learn.shim_entry import _distance

    def moving_boxes(x, y0, y1, under):
        for key, z, protrusion in (
            ("shoe", h["slide_z_mm"], counterbore(spec.slide_thread)[1]),
            ("post", h["shoe_top_z_mm"], 0.),
            ("arm", h["tray_bottom_z_mm"]-spec.arm_thickness_mm, counterbore(spec.post_thread)[1]),
        ):
            width, length, height = h[key+"_size_mm"]
            cy = h[key+"_y_mm"]
            yield key, ((x-width/2, x+width/2), (cy+y0-length/2, cy+y1+length/2),
                        (z-under, z+height+protrusion))

    records = h["sweep"] = []
    for row in rows:
        head, base = _placed(row, "released", load)
        path = row["pick_path"]
        under = path["undertravel_mm"]
        active = "Load"+str(row["active"])+"_0"
        lo, hi = _bounds(base.pop("Receiver"))
        x = (lo[0]+hi[0])/2
        if abs((lo[1]+hi[1])/2) > 1e-6 or abs(lo[2]-h["tray_bottom_z_mm"]) > 1e-6:
            raise ValueError("receiver bridge requires a centered, upright rest")
        stop = row["pick_sweep"]["candidates"][0]["cycle"]["stop"]
        ends = sorted((-h["sign"]*stop["insert"]["overrun_mm"],
                       travel+h["sign"]*stop["withdraw"]["overrun_mm"]))
        for parked in (False, True):
            bounds = {}
            for name, body in {**head, **base}.items():
                a, b = _bounds(body)
                # Fingers only close across X while translating the bridge.
                # At park include all head positions and the full lift.
                across = name.startswith("Finger") or (parked and name in head)
                drop = path["drop_mm"] if parked and (name == active or name.startswith("Finger")) else 0.
                bounds[name] = ((-1e9, 1e9) if across else (a[0], b[0]), (a[1], b[1]), (a[2]-drop, b[2]))
            record = dict(station=row["active"], phase="park" if parked else "transfer", checks=0)
            interval = (travel, travel) if parked else ends
            for part, box in moving_boxes(x, *interval, under):
                for i, (a, b) in enumerate(box):
                    lower[i], upper[i] = min(a, lower[i]), max(b, upper[i])
                for name, obstacle in bounds.items():
                    sep = _distance(box, obstacle)
                    record["checks"] += 1
                    if sep < record.get("lower_bound_mm", math.inf):
                        record.update(lower_bound_mm=sep, pair=[part, name])
            if record["lower_bound_mm"] <= spec.gap_mm+1e-7:
                key = "bridge_"+record["phase"]+"_clearance"
                if key not in h["issues"]:
                    h["issues"].append(key)
            records.append(record)


def plate_reference(job):
    """Drill reference material from explicit XY coordinates, not drawing annotations."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder

    p = job["parameters"]
    x, y, t = p["Length"], p["Width"], p["Thick"]
    body = BRepPrimAPI_MakeBox(gp_Pnt(-x/2, -y/2, 0), x, y, t).Solid()
    for feature in job["features"]:
        cuts = [(tap_drill(feature["size"]) if feature.get("type") == "tapped" else feature["size"], -1.)]
        if seat := feature["counterbore"]:
            cuts.append((seat["diameter"], t-seat["depth"]))
        for a, b in feature["positions"]:
            for diameter, start in cuts:
                tool = _cylinder((a, b, 0.), (0., 0., 1.), diameter/2, start, t+1)
                cut = BRepAlgoAPI_Cut(body, tool)
                if not cut.IsDone() or cut.Shape().IsNull():
                    raise ValueError("invalid bridge plate bore")
                body = cut.Shape()
    return body


def _slide_access(shoe, frame, bodies, radius):
    """Test straight entry from above the measured four-part assembly, before and after fitting the arm."""
    from .ir.assembly_resolve import apply
    from .learn.step_access import _cylinder
    from .learn.step_pair import _bounds, _common

    top = max(_bounds(body)[1][2] for body in bodies.values())+radius
    group, = [feature for feature in shoe["features"] if feature["name"] == "Slide"]
    holes = []
    for x, y in group["positions"]:
        # Local bottom becomes the upward-facing side of the inverted shoe.
        point = apply(frame, (x, y, 0.))
        tool = _cylinder(point, (0., 0., 1.), radius, 0., top-point[2])
        blocked = []
        for key, body in bodies.items():
            volume = _common(tool, body)
            if not math.isfinite(volume) or abs(volume) > 1e-6:
                blocked.append(key)
        holes.append(dict(start_mm=point, blocked_by=blocked))
    prior = {"BridgePost", "BridgeShoe"} | {key for key in bodies if key.startswith("BaseBolt")}
    before = all(not prior.intersection(h["blocked_by"]) for h in holes)
    return dict(radius_mm=radius, end_z_mm=top, holes=holes, clear_before_arm=before,
                clear_when_complete=all(not h["blocked_by"] for h in holes), full_installation_verified=False)


def check_bridge(planned, capture, snapshot, shapes, tray, *, tool_radius_mm=None, post_stack=None,
                 interference=None, stock_search=None, tray_mount=None, installed=None):
    """Compare each unique solid independently, then use their measured transforms."""
    from itertools import combinations
    from pathlib import Path
    from .ir.assembly_resolve import matmul, rotate_xyz, same_frame, translate
    from .learn.screw_routes import flat_parts
    from .learn.step_pair import _common, _mounted
    from .learn.step_sections import _compare_solid
    from .opposed_pilots import opposed_solid

    name, items = flat_parts(snapshot, capture.configuration, capture.assembly_sha256)
    definition = planned["assembly"]
    expected = {v["part"]["name"]: v["part"] for v in planned["jobs"]}
    screws = {v["name"]: v for v in planned.get("standard_parts", [])}
    expected.update(screws)
    if (Path(name).name != definition["name"]+".SLDASM" or expected.keys() != capture.parts.keys()
            or shapes.keys() != expected.keys() or len(items) != len(definition["components"])):
        raise ValueError("bridge capture must cover exactly the specified assembly and parts")
    if screws:
        if (not post_stack or not isinstance(interference, dict) or interference.get("file") != name
                or interference.get("native_sha256") != snapshot["native_sha256"]
                or set(interference.get("references", [])) != set(snapshot["native_sha256"])-{name}):
            raise ValueError("post screw interference must match assembly and all native references")
    issues, comparisons, placed, frames = [], {}, {}, {}
    occurrences, fasteners = {}, {}
    remaining = dict(items)
    for item in definition["components"]:
        source = item["source"].removeprefix("part:")
        key = item["id"]
        part, ref = expected[source], capture.parts[source]
        path = Path(name).with_name(source+".SLDPRT")
        hits = [instance for instance, (file, cfg, _) in remaining.items() if Path(file) == path
                and cfg == ref.configuration and snapshot["native_sha256"][file] == ref.native_sha256]
        if not hits:
            raise ValueError("bridge native identity mismatch: "+source)
        pose = item["place"]
        goal = matmul(translate(*pose["offset"]), rotate_xyz(*pose["rotate"]))
        matches = [n for n in hits if same_frame(remaining[n][2], goal, tol=1e-5)]
        if len(matches) != 1:
            issues.append(key+"_pose")
        instance = matches[0] if matches else hits[0]
        occurrences[key] = instance
        frame = frames[key] = remaining.pop(instance)[2]
        placed[key] = _mounted(shapes[source], frame[:3])
        if source in screws:
            fasteners[key] = part
        if source in comparisons:
            continue
        if source == "StationRest":
            solid = tray
            if tray_mount:
                from .tray_mount import tray_reference

                solid = tray_reference(tray, tray_mount)
        elif source == "BridgePost":
            q = part["parameters"]
            solid = opposed_solid(q["Height"], q["Width"], q["Stock"], q["Spacing"], q["Pilot"], q["Depth"],
                                  part["features"][0]["drill_point_angle"], row_pitch=q.get("RowPitch"))
        elif source in screws:
            from .post_trial import socket_reference

            solid = socket_reference(part)
        else:
            solid = plate_reference(part)
        comparisons[source] = _compare_solid(shapes[source], solid)
        if not comparisons[source]["matched"]:
            issues.append(source+"_shape")
    pairs = []
    for first, second in combinations(placed, 2):
        volume = _common(placed[first], placed[second])
        contact = "BridgePost" in (first, second) and (first in fasteners or second in fasteners)
        if tray_mount and "BridgeArm" in (first, second):
            contact = contact or any(k in fasteners and fasteners[k]["name"] == "TrayScrew"
                                     for k in (first, second))
        if not math.isfinite(volume) or (not contact and abs(volume) > 1e-6):
            issues.append(first+"_"+second+"_overlap")
        row = dict(pair=[first, second], common_mm3=volume)
        if contact:
            row["requires_annulus_check"] = True
        pairs.append(row)
    access = None
    if not issues and tool_radius_mm is not None:
        access = _slide_access(expected["BridgeShoe"], frames["BridgeShoe"], placed, tool_radius_mm)
        if not access["clear_before_arm"]:
            issues.append("slide_installation_blocked")
    from .learn.step_pair import _bounds

    extents = [_bounds(body) for body in placed.values()]
    report = dict(issues=issues, solids=comparisons, pairs=pairs, slide_access=access,
                  measured_bounds_mm=[[op(box[end][axis] for box in extents) for axis in range(3)]
                                      for end, op in enumerate((min, max))],
                  thread_verified=False, attachment_verified=False, production_release=False)
    if not issues and post_stack is not None:
        from .post_screws import inspect_post_stack

        raw, spec, selected = post_stack
        stack = inspect_post_stack(raw, frames, placed, spec, selected, fasteners=fasteners)
        report["post_stack"] = stack
        if stock_search:
            from .bridge_stock import audit_stock

            pattern = audit_stock(spec, stock_search, stack["sites"], _bounds(placed["BridgePost"]))
            report["post_pattern"] = pattern
            if not pattern["matched"]:
                issues.append("post_pattern")
        if not stack["matched"]:
            issues.append("post_tool_blocked")
        if fasteners:
            from .post_trial import post_contacts

            rest = None
            if tray_mount:
                from .tray_mount import inspect_tray

                result = inspect_tray(raw, frames, placed, fasteners, spec, tray_mount)
                report["tray_stack"] = result
                if not result["matched"]:
                    issues.append("tray_tool_or_pitch")
                rest = result, spec.tray_mount, tray_mount["selected"]
            audit = post_contacts(stack, spec.post_screws, selected, frames, occurrences,
                                  fasteners, placed, interference, tray=rest)
            report["post_contacts"] = audit
            issues.extend(audit["issues"])
    if installed is not None and not issues:
        installed.update(placed)
    return dict(matched=not issues, **report)

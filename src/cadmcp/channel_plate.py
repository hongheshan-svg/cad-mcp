"""Design an end-open actuator seat from a fixed mounting row and pilot datum."""
from pydantic import Field, model_validator

from .blind_fastening import InstalledJointFiles
from .counterbore_joint import CounterboreJoint, ScrewScreen, plan_counterbore_joint
from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Digest, Label
from .errors import CadError
from .fork_joint import ForkJoint
from .hex_key import KeyExport, KeyStudy
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.end_channel import channel_sections
from .ir.resolve import resolve_part
from .jaw_pickup import Pose
from .mount_offset import ThroughMount
from .linear_sweep import LinearSweep
from .neighbor_relief import NeighborRelief
from .rules import check_part
from .slot_layout import Allowance, Length, Position
from .stepped_joint import _rigid_matrix


class ChannelBlank(Strict):
    length_mm: Length
    width_mm: Length
    recess_mm: Length
    recess_depth_mm: Length
    nose_mm: Length | None = Field(None, description="调整开口端，保持安装孔列、导向轴和槽根位置不变")
    fitting_turn_deg: float | None = Field(None, strict=True, ge=-180, le=180,
                                           description="预装角相对快照的增量，绕气口向外法向按右手定则")
    total_cost: Allowance | None = Field(None, description="该候选配套方案的总成本，同币种同工况")


class ChannelWithdrawal(Strict):
    travel_x_mm: Position = Field(description="拆除紧固件后，沿座板局部 X 的有符号直退距离")
    clearance_mm: Length
    carry_paths: list[Label] = Field(default_factory=list, max_length=32, description="随座板一起移动的邻件实例")
    sliding_pairs: list[tuple[Label, Label]] = Field(default_factory=list, max_length=16,
                                                   description="明确允许起点贴合的移动件、固定件实例路径对，含座板与基板")

    @model_validator(mode="after")
    def check_path(self):
        if not self.travel_x_mm or len(set(self.carry_paths)) != len(self.carry_paths):
            raise ValueError("require nonzero withdrawal and distinct carried occurrences")
        if len(set(self.sliding_pairs)) != len(self.sliding_pairs):
            raise ValueError("duplicate sliding pair")
        return self


class HoseOutlet(Strict):
    mouth_mm: Length = Field(description="出管口端面内径")
    tube_od_mm: Length
    straight_mm: Length = Field(description="从端面向外试留的直管长度，直退前先拆管")
    gap_mm: Length


class GuidePose(Strict):
    basis: Label
    tilt_deg: float = Field(strict=True, ge=0, lt=90, description="绕槽底孔心、任意面内轴的倾角上界")
    lift_mm: tuple[Allowance, Allowance] = Field(description="沿座板正 Z 的净抬升下限和上限，已计轴向误差")

    @model_validator(mode="after")
    def ordered(self):
        if self.lift_mm[0] > self.lift_mm[1]:
            raise ValueError("lift limits must be in ascending order")
        return self


class GuideSupport(Strict):
    basis: Label
    bore_edge_loss_mm: Allowance = Field(description="座板孔口倒角、圆角等不计支承的单边径向宽度上界")
    spigot_edge_loss_mm: Allowance = Field(description="缸肩根部退刀、圆角等不计支承的单边径向宽度上界")
    min_band_mm: Length = Field(description="绕气缸轴线的连续支承环最小径向宽度")
    min_area_mm2: Length = Field(description="同一完整支承环的最小投影面积")


class GuideFit(Strict):
    basis: Label
    bore_limits_mm: tuple[Length, Length] = Field(description="成品导向孔直径下限、上限")
    spigot_limits_mm: tuple[Length, Length] = Field(description="气缸定位段外径下限、上限")
    min_radial_gap_mm: Allowance
    registration_error_mm: Allowance = Field(description="孔轴及配套件相对定位的附加偏移上界，未含径向游隙")
    profile_loss_mm: Allowance = Field(description="两侧外形偏差造成的合计间隙损失上界")
    shoulder_gap_mm: Length = Field(description="槽壁与缸肩最小横向间隙")
    pose: GuidePose | None = None
    support: GuideSupport | None = None

    @model_validator(mode="after")
    def check_limits(self):
        if any(low > high for low, high in (self.bore_limits_mm, self.spigot_limits_mm)):
            raise ValueError("diameter limits must be in ascending order")
        return self


class FittingOrientation(Strict):
    basis: Label
    fitting_path: Label
    host_path: Label
    stem_mm: Length
    angle_error_deg: float = Field(strict=True, ge=0, le=10)
    neighbor_gap_mm: Length
    outlet: HoseOutlet | None = None
    guide_fit: GuideFit | None = None


class ChannelInstallation(InstalledJointFiles):
    clearances_mm: dict[Label, Length] = Field(default_factory=dict, max_length=64,
                                               description="相邻件实例路径到最小静态间隙，含公差及预留")
    withdrawal: ChannelWithdrawal | None = None
    fitting_orientation: FittingOrientation | None = None


class RowTap(Strict):
    size: str = Field(pattern=r"^M[0-9]+(\.[0-9]+)?$")
    y_mm: Position


class MountSupport(Strict):
    basis: Label
    min_nominal_area_mm2: Length = Field(description="安装面名义接触投影面积下限")
    min_band_mm: Length = Field(description="每个安装孔周围连续贴合环的最小径向宽度")
    seat_break_mm: Allowance = Field(description="座板安装面孔口、外缘和邻孔单边退让上界")
    backing_break_mm: Allowance = Field(description="基板接触面外缘和其他开口的单边退让上界")
    tap_entry_break_mm: Allowance = Field(description="基板攻牙入口从螺纹公称半径向外的额外径向退让上界")
    band_loss_mm: Allowance = Field(description="另计尺寸、偏位等造成的合计环宽损失上界，不重复计入边缘退让")
    row_tap_exit_mm: Length | None = Field(None, description="附加螺纹孔向基板方向需留的公称直径圆柱净空长度")


class BackingNeighbor(Strict):
    instance: Label
    configuration: Label
    step: Label
    sha256: Digest
    backing_from_part_mm: Pose = Field(description="邻件 STEP 到基板的 4×4 刚体变换，平移用 mm")
    min_seat_gap_mm: Length = Field(description="邻件到每个座板的最小净距，含误差。仅适用于应分离的邻件")
    through_mount: ThroughMount | None = Field(None, description="基板沉孔穿螺钉至邻件通螺纹孔，按平行轴试算")
    fork_joint: ForkJoint | None = Field(None, description="与固定接头配合的半圆底开口叉，按声明包络试算")
    saved_coupler: Label | None = Field(None, description="可选 SW 接头原件绝对路径，按 fork_joint.identity 核摘要并比较显示包络")

    @model_validator(mode="after")
    def check_pose(self):
        _rigid_matrix(self.backing_from_part_mm)
        if self.saved_coupler is not None and not (self.fork_joint and self.fork_joint.identity):
            raise ValueError("saved coupler requires fork joint identity")
        return self


class BackingLayout(Strict):
    basis: Label
    step: Label
    sha256: Digest
    outward: tuple[Position, Position, Position] = Field(description="基板坐标系中安装面朝外的单位法向")
    opening: tuple[Position, Position, Position] = Field(description="同一坐标系中座板开口的单位方向，与法向垂直")
    expected_rows: int = Field(strict=True, ge=1, le=12, description="该面预期安装座数量，每座独占一组盲孔")
    min_gap_mm: Length = Field(description="座板之间所需名义最小间隙，含误差及预留")
    neighbors: list[BackingNeighbor] = Field(default_factory=list, max_length=32)
    relief: NeighborRelief | None = None
    sweep: LinearSweep | None = None
    export_step: bool = False

    @model_validator(mode="after")
    def check_neighbors(self):
        if self.sweep:
            reserved = {"Backing", *(f"Seat{i+1}" for i in range(self.expected_rows))}
            names = {n.instance for n in self.neighbors}
            if reserved.intersection(names):
                raise ValueError("reserved backing sweep instance")
            self.sweep.cover(reserved | names)
            carried = reserved | {n.instance for n in self.neighbors if n.through_mount}
            if not carried.issubset(self.sweep.moving):
                raise ValueError("backing, seats and bolted neighbors must travel together")
        if self.relief and not any(n.instance == self.relief.instance and n.through_mount for n in self.neighbors):
            raise ValueError("relief requires a named neighbor with a verified through mount")
        if len({n.instance.casefold() for n in self.neighbors}) != len(self.neighbors):
            raise ValueError("provide distinct backing neighbor instances")
        if len({(n.sha256, n.backing_from_part_mm) for n in self.neighbors}) != len(self.neighbors):
            raise ValueError("repeated backing neighbor placement")
        return self


class ChannelPlate(Strict):
    basis: Label
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
    title: Label
    material: Label
    density_kg_m3: Length
    surface_treatment: Label
    thickness_mm: Length
    floor_mm: Length
    guide_diameter_mm: Length
    axis_offset_mm: Length = Field(description="安装孔列到导向孔轴的距离，沿 +X")
    nose_mm: Length = Field(description="导向孔轴至开口端面的距离")
    channel_width_mm: Length
    channel_run_mm: Length
    root_radius_mm: Length
    nose_chamfer_mm: Length
    rear_chamfer_mm: Length
    pitch_mm: Length
    count: int = Field(strict=True, ge=2, le=12)
    row_tap: RowTap | None = None
    mount_support: MountSupport | None = None
    backing_layout: BackingLayout | None = None
    hex_key: KeyStudy | None = Field(None, description="按全部实装位置和基板排布联选螺钉与直端 L 形内六角扳手")
    key_recess_sizes_mm: list[Length] = Field(default_factory=list, max_length=32,
                                             description="允许的沉孔直径系列。头部进退余量不足时另试最小可容纳直径")
    backing_key_export: KeyExport | None = Field(None, description="导出基板、全部座板、螺钉及一把扳手的几何检具")
    clearance_mm: Length
    pilot_mm: Length
    drill_depth_mm: Length
    thread_depth_mm: Length
    screws: ScrewScreen
    support_rear_mm: Length = Field(description="孔列至支承背边的可用距离")
    max_rear_overhang_mm: Allowance
    required_mount_wall_mm: Length
    required_guide_wall_mm: Length | None = Field(None, description="导向孔至成品外轮廓的最低剩余壁厚")
    installations: list[ChannelInstallation] = Field(default_factory=list, max_length=4)
    revision: str = Field("T1", pattern=r"^T[1-9][0-9]{0,2}$")
    wall_loss_mm: Allowance = Field(description="加工、偏位和表面处理等单边余壁损失上界")
    currency: str | None = Field(None, pattern=r"^[A-Z]{3}$")
    choices: list[ChannelBlank] = Field(min_length=1, max_length=32)
    export_step: bool = False
    export_installation: int | None = Field(None, strict=True, ge=0, le=3,
                                            description="另导出选定快照的局部预装 STEP，快照从 0 开始编号")

    @model_validator(mode="after")
    def check(self):
        if not 0 < self.floor_mm < self.thickness_mm:
            raise ValueError("floor must be inside the plate")
        if not (self.nose_mm < self.channel_run_mm < self.nose_mm+self.axis_offset_mm
                and self.root_radius_mm < min(self.channel_run_mm, self.channel_width_mm/2)):
            raise ValueError("channel must contain the pilot axis and stop before the screw row")
        if not self.pilot_mm < self.screws.major_mm < self.clearance_mm:
            raise ValueError("check mounting drill, screw and through clearance")
        if (self.installations or self.backing_layout) and self.required_guide_wall_mm is None:
            raise ValueError("specify the guide wall requirement for an installed trial")
        if self.backing_layout and not self.mount_support:
            raise ValueError("a backing layout requires mount support criteria")
        if self.backing_layout and self.backing_layout.sweep:
            trials = len(self.choices)*(2 if self.key_recess_sizes_mm else 1)
            if trials*self.backing_layout.sweep.budget > 8192:
                raise ValueError("split large backing sweep studies by blank")
        if self.backing_layout and self.backing_layout.neighbors:
            layout = self.backing_layout
            variants = len(self.choices)*(2 if self.key_recess_sizes_mm else 1)
            if variants*layout.expected_rows*len(layout.neighbors) > 1024:
                raise ValueError("split blank choices for the backing neighbor review")
            if self.backing_key_export and 2+layout.expected_rows*(1+self.count)+len(layout.neighbors) > 64:
                raise ValueError("backing key export exceeds 64 solids")
        if self.key_recess_sizes_mm and not self.hex_key:
            raise ValueError("recess alternatives require a tool study")
        if self.hex_key:
            self.hex_key.check_socket(self.screws)
            if not self.mount_support:
                raise ValueError("check mounting support before selecting a common hex key")
            seats = len(self.installations) + (self.backing_layout.expected_rows if self.backing_layout else 0)
            trials = len(self.choices)*(2 if self.key_recess_sizes_mm else 1)
            if seats*self.count*len(self.hex_key.poses)*len(self.screws.options)*trials > 1024:
                raise ValueError("split large hex key studies by blank or screw option")
        if self.backing_key_export:
            k = self.backing_key_export
            if (not self.hex_key or not self.backing_layout or k.context_paths
                    or k.site >= self.count*self.backing_layout.expected_rows
                    or k.pose_code not in {pose.code for pose in self.hex_key.poses}):
                raise ValueError("select a backing layout site and declared key without extra context paths")
        if self.mount_support:
            if not (self.installations or self.backing_layout):
                raise ValueError("mount support requires an installed backing solid")
            if self.mount_support.row_tap_exit_mm is not None and not self.row_tap:
                raise ValueError("rear clearance requires a row tap")
        indexing = any(ref.fitting_orientation for ref in self.installations)
        if self.export_installation is not None and self.export_installation >= len(self.installations):
            raise ValueError("select a supplied installation for local STEP export")
        if (any((b.fitting_turn_deg is not None) != indexing for b in self.choices)
                or any(bool(ref.fitting_orientation) != indexing for ref in self.installations)):
            raise ValueError("specify the fitting for every installation and an explicit angle for every blank")
        for ref in self.installations:
            if fitting := ref.fitting_orientation:
                if fitting.guide_fit:
                    lo, hi = fitting.guide_fit.bore_limits_mm
                    if not lo <= self.guide_diameter_mm <= hi:
                        raise ValueError("nominal guide bore outside finished limits")
                if fitting.outlet and fitting.outlet.tube_od_mm > fitting.outlet.mouth_mm:
                    raise ValueError("tube exceeds the specified entrance")
                if fitting.fitting_path not in ref.clearances_mm or fitting.host_path == fitting.fitting_path:
                    raise ValueError("specify distinct fitting and host paths and a fitting-to-seat clearance")
                route = ref.withdrawal
                if route and (not {fitting.host_path, fitting.fitting_path} <= set(route.carry_paths)
                              or any(fitting.fitting_path in pair for pair in route.sliding_pairs)):
                    raise ValueError("withdraw the fitting and its host together without fitting sliding contacts")
        if any(b.total_cost is not None for b in self.choices) and not self.currency:
            raise ValueError("identify the common cost currency")
        return self


def _spec(q, b):
    params = dict(Length=b.length_mm, Width=b.width_mm, Thickness=q.thickness_mm, Floor=q.floor_mm,
                  Guide=q.guide_diameter_mm, Offset=q.axis_offset_mm, Nose=b.nose_mm or q.nose_mm,
                  SlotWidth=q.channel_width_mm, SlotLength=q.channel_run_mm, Root=q.root_radius_mm,
                  FrontC=q.nose_chamfer_mm, RearC=q.rear_chamfer_mm, Pitch=q.pitch_mm, Count=q.count,
                  SeatDia=b.recess_mm, SeatDepth=b.recess_depth_mm,
                  Front="Offset+Nose", Rear="Length-Front", EndRow="(Count-1)*Pitch/2")
    if b.nose_mm is not None:
        params.update(RootOffset=q.axis_offset_mm+q.nose_mm-q.channel_run_mm, SlotLength="Front-RootOffset")
    features = [
        dict(feature="pocket", name="Channel", depth="Thickness-Floor",
             profile=dict(shape="rect", width="SlotLength", height="SlotWidth",
                          center=["Front-SlotLength/2", 0])),
        dict(feature="hole", name="GuideBore", type="simple", at="Floor", size="Guide",
             positions=[["Offset", 0]]),
        dict(feature="hole", name="Mounts", type="counterbore", size=q.clearance_mm,
             counterbore=dict(diameter="SeatDia", depth="SeatDepth"),
             pattern=dict(kind="grid", origin=[0, "-EndRow"], ny="Count", dy="Pitch"))]
    if q.row_tap:
        params["TapOffset"] = q.row_tap.y_mm
        features.append(dict(feature="hole", name="RowTap", type="tapped", size=q.row_tap.size,
                             positions=[[0, "TapOffset"]]))
    for name, x, half, z, size in [
        ("Roots", "Front-SlotLength", "SlotWidth/2", "(Thickness+Floor)/2", "Root"),
        ("NoseCorners", "Front", "Width/2", "Thickness/2", "FrontC"),
        ("RearCorners", "-Rear", "Width/2", "Thickness/2", "RearC"),
    ]:
        features.append(dict(feature="fillet" if name == "Roots" else "chamfer", name=name, size=size,
                             edges="points", points=[[x, sign+half, z] for sign in ("-", "")]))
    return PartSpec.model_validate(dict(
        name=q.name, part_no="TEST-"+q.name, title=q.title, material=q.material,
        material_density_kg_m3=q.density_kg_m3, surface_treatment=q.surface_treatment, parameters=params,
        base=dict(type="extrude", thickness="Thickness",
                  profile=dict(shape="rect", width="Length", height="Width", center=["Front-Length/2", 0])),
        features=features, references=[dict(name="CS_Mount", origin=[0, 0, 0]),
                                       dict(name="CS_Guide", origin=["Offset", 0, "Floor"])]))


def _support_notes(installations):
    from decimal import Decimal

    guides = [f.guide_fit for ref in installations
              if (f := ref.fitting_orientation) and f.guide_fit]
    edges = [g.support.bore_edge_loss_mm for g in guides if g.support]
    if not edges:
        return []
    # One common plate. Keep the specified allowance, never enlarge it to a
    # calculated maximum or round it up to a convenient cutter setting.
    low = max(g.bore_limits_mm[0] for g in guides)
    high = min(g.bore_limits_mm[1] for g in guides)
    if low > high:
        raise ValueError("no common guide bore interval")

    def mm(value):
        return format(Decimal(str(value)), "f")

    return [f"试算成品导向孔直径 {mm(low)}～{mm(high)}，待审。",
            f"试算导向孔槽底侧孔口径向退让不大于 {mm(min(edges))}，待审。"]


def _drawing(q, scale):
    extra = _support_notes(q.installations)
    if q.mount_support:
        s = q.mount_support
        extra.extend([f"试算座板安装面孔口及外缘单边退让不大于 {s.seat_break_mm}，待审。",
                      f"配板试算边缘退让 {s.backing_break_mm}，攻牙入口单边另计 {s.tap_entry_break_mm}，须核实。"])
    if q.mount_support and q.row_tap:
        exit_mm = q.mount_support.row_tap_exit_mm
        note = (f"试算装后向基板侧留空 {exit_mm}，待审" if exit_mm is not None
                else "装后背面净空待核，不保证穿出")
        extra.append(f"列内 {q.row_tap.size} 通孔仅穿座板，{note}。")
    return DrawingSpec.model_validate(dict(
        model=q.name, sheet="A2", orientation="landscape", projection="first_angle",
        scale=scale, views=[dict(type=t) for t in ("front", "top", "left")]+[
            dict(type="iso", scale=min(scale, 1.5) if scale != "auto" else "sheet")], hole_table=True,
        sections=[dict(kind="full", view="front", through=["GuideBore"], label="A")],
        title_block=dict(designer="AI", revision=q.revision),
        notes=["几何试算，禁止投产。配合、强度、防松及工艺待复核。",
               "槽宽 [[=SlotWidth]]，两处槽根 R[[=Root]]，底厚 [[=Floor]]。",
               # Suppress binary cancellation in derived reference distances only.
               "沉孔至后直边 [[=round((Rear-SeatDia/2)*1e9)/1e9]]，"
               "至侧直边 [[=round((Width/2-EndRow-SeatDia/2)*1e9)/1e9]]，另核倒角。",
               "安装孔列至导向孔轴 [[=Offset]]，孔列至后直边 [[=round(Rear*1e9)/1e9]]。",
               "导向孔至前直边 [[=round((Nose-Guide/2)*1e9)/1e9]]，另核倒角、配合及邻件间隙。",
               *extra]))


def _evaluate(q, spec, row):
    p = resolve_part(spec)
    row["findings"] = check_part(p)
    sections = channel_sections(p.profile, p.thickness, p.pockets[0], p.holes, p.finishes)
    if not sections or any(f["severity"] == "error" for f in row["findings"]):
        row["failures"].append("check_channel_edges_and_openings")
        return
    mounts, = [h for h in p.holes if h.name == "Mounts"]
    diameter, depth = mounts.cbore
    walls = [min(m["outer_wall_mm"], m["rim_gap_mm"]) for m in sections["openings"] if m["name"] == "Mounts"]
    overhang = max(0., -p.bbox.xmin-q.support_rear_mm)
    worst = min(walls)-q.wall_loss_mm
    guide, = [m for m in sections["openings"] if m["name"] == "GuideBore"]
    guide_wall = guide["outer_wall_mm"]-q.wall_loss_mm
    rear_min = diameter/2+q.required_mount_wall_mm+q.wall_loss_mm
    rear_max = q.support_rear_mm+q.max_rear_overhang_mm
    # Straight-edge limits are necessary only. A diagonal corner or a slot
    # can still invalidate a blank which fits within these limits.
    row["straight_edge_limits"] = dict(
        min_rear_mm=rear_min, max_rear_mm=rear_max,
        min_rear_overhang_mm=max(0., rear_min-q.support_rear_mm),
        min_width_mm=(q.count-1)*q.pitch_mm+2*rear_min,
        min_nose_mm=(q.guide_diameter_mm/2+q.required_guide_wall_mm+q.wall_loss_mm
                     if q.required_guide_wall_mm is not None else None))
    row.update(**sections, mass_kg=p.mass_kg, volume_mm3=p.volume_mm3,
               rear_overhang_mm=overhang, worst_mount_wall_mm=worst, worst_guide_wall_mm=guide_wall)
    if q.required_guide_wall_mm is not None and guide_wall < q.required_guide_wall_mm-1e-8:
        row["failures"].append("guide_wall")
    if overhang > q.max_rear_overhang_mm+1e-8:
        row["failures"].append("rear_overhang")
    if worst < q.required_mount_wall_mm-1e-8:
        row["failures"].append("mount_wall")
    sites = [dict(plate="Seat", tap="Base", entry_mm=[*i.uv, 0], inward=[0, 0, -1],
                  web_mm=p.thickness-depth, seat_diameter_mm=diameter, seat_depth_mm=depth,
                  clearance_diameter_mm=mounts.drill, drill_diameter_mm=q.pilot_mm,
                  drill_depth_mm=q.drill_depth_mm) for i in mounts.instances]
    joint = CounterboreJoint(**q.screws.model_dump(), sites=sites, tap_type="blind",
                             thread_depth_mm=q.thread_depth_mm)
    result = plan_counterbore_joint(joint)
    row.update(sites=sites, screw_options=result["options"], screw_index=result["selected"])
    if result["selected"] is None:
        row["failures"].append("no_matching_screw")
    if not row["failures"]:
        from .render_svg import render

        for scale in (4., 3., 2., 1.5, "auto"):
            sheet = _drawing(q, scale)
            try:
                plan = plan_part_drawing(sheet, p, frame_left_mm=25)
            except CadError:
                continue
            row["drawing_findings"] = check_drawing(plan)
            if any(f["severity"] == "error" for f in row["drawing_findings"]):
                continue
            _, audit = render(plan, p)
            if any(audit[k] for k in ("collisions", "frame_clashes", "outside", "crossings")):
                continue
            row["hole_table"] = audit["hole_table_rows"]
            row["drawing_scale"] = plan.scale
            return p, sheet, plan
        row["failures"].append("drawing_layout")


def _coupler_checks(neighbors, inspect):
    records = {}
    for i, n in enumerate(neighbors, 1):
        if n.saved_coupler is None:
            continue
        if inspect is None:
            raise ValueError("saved couplers require verified inspection")
        joint = n.fork_joint
        digest = joint.identity.source_sha256
        record = inspect(n.saved_coupler, digest, joint)
        if record["source_sha256"] != digest:
            raise ValueError("coupler source changed")
        if record["underestimated_risks"]:
            raise ValueError(f"Neighbor{i} coupler gauge understates risk in " +
                             ", ".join(record["underestimated_risks"]))
        records[f"Neighbor{i}"] = record
    return records


def design_channel_plate(request, *, load_installation=None, load_backing=None, inspect_coupler=None):
    q = ChannelPlate.model_validate(request)
    if q.installations and load_installation is None:
        raise ValueError("installed trials require verified assembly inputs")
    layout = None
    if q.backing_layout:
        from .learn.backing_layout import prepare_layout, check_layout, export_layout

        if load_backing is None:
            raise ValueError("backing layout requires a verified STEP source")
        saved = _coupler_checks(q.backing_layout.neighbors, inspect_coupler)
        layout = prepare_layout(q, load_backing(q.backing_layout), load_backing)
        if saved:
            layout["registration"]["saved_couplers"] = saved
    scenes = [load_installation(q, ref) for ref in q.installations]
    rows, valid = [], {}
    choices, revised = list(q.choices), {}
    if q.hex_key:
        from .learn.channel_keys import screen_keys, export_keys, recess_trials

        choices, revised = recess_trials(q)

    trial = None
    relief = q.backing_layout.relief if q.backing_layout else None
    if relief and relief.blank_index >= len(choices):
        raise ValueError("relief blank index outside resolved choices")
    for i, blank in enumerate(choices):
        row = dict(index=i, blank=blank.model_dump(), failures=[])
        if i in revised:
            row["revised_from"] = revised[i]
        rows.append(row)
        try:
            spec = _spec(q, blank)
            candidate = _evaluate(q, spec, row)
            if candidate and (scenes or layout):
                from .learn.channel_export import channel_solid
                from .learn.channel_installation import check_fit

                solid = channel_solid(candidate[0])
                if layout:
                    row["backing_layout"] = check_layout(q, layout, solid, row["straight_edge_limits"]["min_rear_mm"])
                    row["failures"].extend(row["backing_layout"]["failures"])
            if candidate and scenes:
                row["fits"] = [check_fit(solid, scene, blank.fitting_turn_deg) for scene in scenes]
                for fit in row["fits"]:
                    for failure in fit["failures"]:
                        if failure not in row["failures"]:
                            row["failures"].append(failure)
            if candidate and q.hex_key and not row["failures"]:
                screen_keys(q, row, solid, scenes, layout)
            if relief and relief.blank_index == i and candidate:
                trial = solid, row
        except (CadError, ValueError) as exc:
            row["failures"].append("invalid_candidate")
            row["error"] = str(exc)
            continue
        if candidate and not row["failures"]:
            valid[i] = spec, candidate
    priced = bool(valid) and all(choices[i].total_cost is not None for i in valid)

    def rank(i):
        b = choices[i]
        return (b.total_cost if priced else 0, rows[i]["rear_overhang_mm"], b.length_mm*b.width_mm,
                abs(b.fitting_turn_deg or 0), i)

    chosen = min(valid, key=rank, default=None)
    report = dict(status="hold" if valid else "no_candidate", basis=q.basis, options=rows, trial_index=chosen,
                  cost_compared=priced and len(valid) > 1, currency=q.currency,
                  pending=["strength_and_fastener_retention", "support_contact_and_overhang", "cylinder_fit",
                           "assembly_interference_and_tools", "manufacturing_tolerances", "native_readback"],
                  purchase_authorized=False, production_release=False)
    if q.required_guide_wall_mm is None:
        report["pending"].append("guide_wall_requirement")
    if relief:
        from .learn.neighbor_relief import trial_relief

        if chosen is None and trial is not None:
            report["neighbor_trial"] = trial_relief(q, layout, *trial, load_backing)
        else:
            report["neighbor_trial"] = dict(issues=["no_relief_needed" if valid else "blank_not_evaluable"],
                                            production_release=False, motion_authorized=False)
    if q.hex_key:
        report["pending"].extend(["socket_and_elbow_dimensions", "hand_posture_and_torque",
                                  "real_reindex_clearance", "tool_cost_and_assembly_order"])
    if layout:
        report["backing_registration"] = layout["registration"]
        if "saved_couplers" in layout["registration"]:
            report["pending"].append("saved_coupler_configuration_and_native_geometry")
        report["pending"].extend(["backing_thread_and_opening_direction", "backing_layout_neighbors_and_access"])
        if layout["neighbors"]:
            report["pending"].extend(["neighbor_poses_and_completeness", "neighbor_mutual_clearance_and_motion"])
        if layout["mounts"]:
            report["pending"].extend(["neighbor_thread_head_seating_and_preload", "neighbor_shift_and_kinematics"])
        for n in q.backing_layout.neighbors:
            if n.fork_joint:
                report["pending"].extend(["fork_shoulder_retention_and_load", "joint_geometry_and_full_travel"])
                if n.fork_joint.shoulders:
                    report["pending"].append("joint_disconnection_and_removal_sequence")
                identity = n.fork_joint.identity
                report["pending"].extend(identity.review()["issues"] if identity else ["joint_identity_unknown"])
        report["pending"] = list(dict.fromkeys(report["pending"]))
    if scenes or layout:
        report["motion_authorized"] = False
        if q.mount_support:
            report["pending"].append("mount_pressure_preload_and_bending")
            if q.row_tap:
                report["pending"].append("row_tap_function_and_engagement")
    if scenes:
        report["registrations"] = [s["registration"] for s in scenes]
        report["pending"].append("dynamic_motion_and_proxy_geometry")
        if q.installations[0].fitting_orientation:
            report["pending"].extend(["fitting_indexability_and_locking", "port_thread_and_seal",
                                      "hose_route_and_tool_access"])
            if any((g := ref.fitting_orientation.guide_fit) and g.pose for ref in q.installations):
                report["pending"].extend(["axial_support_and_preload", "tilted_host_and_other_carried_parts"])
    if chosen is not None:
        spec, (p, sheet, plan) = valid[chosen]
        report.update(part=spec.model_dump(mode="json", exclude_none=True), drawing=sheet.planning_payload(),
                      technical_notes=plan.notes)
        if q.export_step:
            from .learn.channel_export import export_channel

            report["step_trial"] = export_channel(p)
        if q.export_installation is not None:
            from .learn.channel_export import export_installed

            report["installed_trial"] = export_installed(p, scenes[q.export_installation],
                                                        choices[chosen].fitting_turn_deg)
        if layout and q.backing_layout.export_step:
            report["backing_trial"] = export_layout(q, layout, channel_solid(p),
                                                    rows[chosen]["straight_edge_limits"]["min_rear_mm"])
        if q.backing_key_export:
            report["backing_key_trial"] = export_keys(q, rows[chosen], layout, channel_solid(p))
    return report

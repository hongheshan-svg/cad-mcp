"""Paired bearing and clearance at a constant-section tangent feeder exit."""
import math

from pydantic import Field, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .feed_index import _scene
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Coordinate, Length, Pose
from .learn.bend_contact import envelope, inspect_profile
from .learn.step_pair import _common, _mounted, _require_solid, _volume
from .rules import check_part, summarize
from .stepped_joint import _rigid_matrix


class BendShoulders(Strict):
    inner_mm: Length = Field(description="轨道中心至径内承托边的距离")
    outer_mm: Length = Field(description="轨道中心至径外承托边的距离")


class BendGuide(Strict):
    basis: Label = Field(description="等截面无缝相切、切向摆正、共面支承、实际误差和重心范围的依据")
    product: RouteExport
    drive_from_product_mm: Pose
    reference_mm: tuple[Coordinate, Coordinate, Coordinate] = Field(
        description="工件当前登记姿态对应的轨道参考点，X 在肩面，Y 在轨道中心，Z 为工件纵向参考")
    tangent_mm: tuple[Coordinate, Coordinate, Coordinate] = Field(description="切点处同一轨道参考，弯道圆心在 −Y")
    radius_mm: Length
    angle_deg: float = Field(strict=True, gt=0, le=90, allow_inf_nan=False)
    length_mm: Length
    before_mm: Length = Field(description="进入直段前覆盖的中心弧长")
    after_mm: Length = Field(description="进入直段后覆盖的中心行程")
    width_mm: Length
    side_mm: Length = Field(description="上部挡边内半宽")
    thickness_mm: Length = Field(description="肩面至底板外表面")
    wall_height_mm: Length
    depth_mm: Length
    min_web_mm: Length
    offset_mm: Length = Field(description="全件共同径向平移误差上界，含实际运行偏移")
    tangent_error_mm: Length = Field(description="整件沿自身切向的平移误差上界")
    edge_error_mm: Length = Field(description="相对轨道中心的单侧肩缘、导向边界各自独立误差上界")
    depth_error_mm: Length
    center_error_yz_mm: tuple[Length, Length]
    min_area_mm2: Length
    min_clearance_mm: Length
    profiles: list[BendShoulders] = Field(min_length=1, max_length=8)
    project: Label
    revision: Label
    part_no: Label
    material: Label

    @model_validator(mode="after")
    def dimensions(self):
        _rigid_matrix(self.drive_from_product_mm)
        if self.radius_mm <= self.width_mm/2 or self.depth_mm <= self.depth_error_mm:
            raise ValueError("invalid turn radius or depth")
        if len({(p.inner_mm, p.outer_mm) for p in self.profiles}) != len(self.profiles):
            raise ValueError("require distinct shoulder trials")
        widest = max(max(p.inner_mm, p.outer_mm) for p in self.profiles)
        if min(self.width_mm/2-self.side_mm-self.edge_error_mm,
               self.side_mm-widest-2*self.edge_error_mm,
               self.thickness_mm-self.depth_mm-self.depth_error_mm) < self.min_web_mm-1e-8:
            raise ValueError("require positive toleranced lands, walls and floor")
        return self


def _section(q, option):
    return PartSpec(name="TangentOutlet", title="偏心槽直线出口", part_no=q.part_no, material=q.material,
        surface_treatment="待核", parameters=dict(Length=q.length_mm, Half=q.width_mm/2, Side=q.side_mm,
            Thick=q.thickness_mm, Height=q.wall_height_mm, Inner=option.inner_mm,
            Outer=option.outer_mm, Depth=q.depth_mm),
        base=dict(type="extrude", thickness="Length", profile=dict(shape="polygon", points=[
            ["-Thick", "-Half"], ["Height", "-Half"], ["Height", "-Side"], [0, "-Side"],
            [0, "-Inner"], ["-Depth", "-Inner"], ["-Depth", "Outer"], [0, "Outer"],
            [0, "Side"], ["Height", "Side"], ["Height", "Half"], ["-Thick", "Half"]])),
        references=[dict(name="CS_Tangent", origin=[0., 0., 0.])])


def _layout(q, profile, work):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism, BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec

    from .learn.channel_export import _solid
    from .render_svg import render

    spec = _section(q, profile)
    part = resolve_part(spec)
    poly = BRepBuilderAPI_MakePolygon()
    for x, y in part.profile.outline:
        poly.Add(gp_Pnt(x, y, 0.))
    poly.Close()
    face = BRepBuilderAPI_MakeFace(poly.Wire()).Face()
    straight = _solid(BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., q.length_mm)).Shape())
    axis = gp_Ax1(gp_Pnt(0., -q.radius_mm, 0.), gp_Dir(-1., 0., 0.))
    arc = _solid(BRepPrimAPI_MakeRevol(face, axis, math.radians(q.angle_deg)).Shape())
    if not math.isclose(_volume(straight), part.volume_mm3, abs_tol=1e-5, rel_tol=1e-8):
        raise ValueError("straight section does not match its spec")
    objects = dict(Arc=arc, Outlet=straight, Product=work)
    if _common(arc, straight) or _common(arc, work) or _common(straight, work):
        raise ValueError("tangent pose contradicts the trial envelope")
    drawing = DrawingSpec(model=part.name, sheet="A3", part_left_reserve_mm=25, scale="auto",
        views=[dict(type=k) for k in ("top", "front", "right", "iso")],
        title_block=dict(Project=q.project, revision=q.revision, designer="AI", Quantity="1"),
        notes=["仅供试算，禁止加工或运行。", "与圆弧相切，肩面共面。内外肩不得镜像。",
               f"对中心线，径内 {profile.inner_mm}，径外 {profile.outer_mm}，单侧 ±{q.edge_error_mm}。",
               f"槽深 {q.depth_mm} ±{q.depth_error_mm}。连接与安装另核。"]).for_ai()
    plan = plan_part_drawing(drawing, part, frame_left_mm=25)
    rules = summarize(check_part(part)+check_drawing(plan, render(plan, part)[1]))
    pose = translate(*q.tangent_mm)
    angle = math.radians(q.angle_deg)
    c, s = math.cos(angle), math.sin(angle)
    x, y, z = q.tangent_mm
    # Both local Z axes point downstream. The curved part lies upstream of
    # the origin, so the path enters at the rotated end of the section.
    entry = [[1., 0., 0., x], [0., c, s, y+q.radius_mm*(c-1)],
             [0., -s, c, z-q.radius_mm*s], [0., 0., 0., 1.]]
    sector = dict(outline_mm=part.profile.outline, radius_mm=q.radius_mm, angle_deg=q.angle_deg,
                  drive_from_entry_mm=entry, drive_from_exit_mm=pose,
                  centerline_length_mm=q.radius_mm*angle)
    return dict(spec=dict(part=spec.model_dump(mode="json"), drawing=drawing.planning_payload()), rules=rules,
                outlet=_scene({"Outlet": straight}), arc=_scene({"Arc": arc}), sector=sector, drive_from_outlet_mm=pose,
                scene=_scene({k: _mounted(v, pose[:3]) for k, v in objects.items()}))


def trial_bend_guide(q, product):
    registered = _mounted(_require_solid(product), q.drive_from_product_mm[:3])
    local = _mounted(registered, translate(*[-v for v in q.reference_mm])[:3])
    evidence = envelope(local, q)
    rows = [inspect_profile(q, p, evidence) for p in q.profiles]
    result = dict(status="hold", scope="continuous_flush_tangent_constant_section_only",
                  product_sha256=q.product.sha256, evidence=evidence, trials=rows,
                  pending=["measured_error_bounds", "lateral_centering", "flush_seam_and_wear", "orientation_and_tipping",
                           "dynamic_load_and_retention", "attachments_and_drive", "installation_and_cost",
                           "neighbor_motion", "native_delivery"], production_release=False, purchase_authorized=False,
                  native_verified=False, motion_authorized=False, jobs=[])
    eligible = [j for j, row in enumerate(rows) if not row["issues"]]
    if not eligible:
        return dict(result, reason="no_joint_clearance_and_bearing_bound")
    # Compare the two minimum margins relative to their respective thresholds.
    chosen = max(eligible, key=lambda j: min(rows[j]["min_area_mm2"]/q.min_area_mm2,
                                              min(rows[j]["clearance_lower_mm"].values())/q.min_clearance_mm))
    result.update(trial_index=chosen, trial=_layout(q, q.profiles[chosen], local))
    if not result["trial"]["rules"]["passed"]:
        result["reason"] = "drawing_rules"
    return result

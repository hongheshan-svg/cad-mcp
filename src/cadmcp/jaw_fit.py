"""Derive mirrored trial jaws from the actual two-hole seats of a three-body gripper."""
import math
from pathlib import Path
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_contact import JawContact, plan_contact
from .jaw_pickup import JawPickup, Pose, check_pickup, size_pickup
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _common, _mounted
from .rules import check_part, summarize
from .selection_order import screening_only

Size = Annotated[float, Field(strict=True, ge=.001, le=10000, allow_inf_nan=False)]
EPS = 1e-6


class JawObservation(Strict):
    basis: Label = Field(description="姿态来源和构型，按气爪局部坐标给出两指位姿")
    finger: RouteExport
    minus: Pose
    plus: Pose


class JawReadback(GuideReadback):
    finger: RouteExport


class JawFit(Strict):
    drive: RouteExport
    basis: Label = Field(description="三实体气爪沿 ±Y 开合，指尖朝 -X。以下尺寸为试装约束，须另核驱动及紧固")
    part_no: Label
    assembly_no: Label
    material: Label
    treatment: Label
    mouth_mm: Size = Field(description="滑块安装面圆孔入口直径，含倒角，不能据此推断螺纹")
    pickup: JawPickup | None = None
    contact: JawContact | None = Field(default=None, description="指定已登记产品与独立图号，规划双滑块移位副本及带件试装，可回读")
    opening_mm: Size | None = Field(default=None, description="导出姿态的目标两指净开口，不是额定行程")
    reach_mm: Size | None = Field(default=None, description="从滑块前端向 -X 至指尖")
    shoulder_gap_mm: Size
    tail_mm: Size = Field(description="后孔中心至后端距离")
    width_mm: Size
    thickness_mm: Size
    clearance_mm: Size
    seat_mm: Size = Field(description="沉孔直径，通孔方案填头部及直进工具包络直径")
    depth_mm: Size | None = Field(default=None, description="省略为通孔，保留外置螺钉头")
    access_mm: Size = Field(description="从外表面沿孔轴向外的检查长度，含外露头部和工具直进距离")
    web_mm: Size = Field(description="孔间、端部、台肩和孔底的最小保留量，含偏差预算")
    support_mm2: Size = Field(description="每指两安装平面最小名义重叠面积，不代表实际承压面积")
    observation: JawObservation | None = None
    readback: JawReadback | None = Field(default=None, description="新制指的原生导出、装配位姿及同版精确干涉回读")

    @model_validator(mode="after")
    def geometry_source(self):
        if self.contact:
            if not self.pickup or self.contact.product not in self.pickup.products:
                raise ValueError("contact requires a registered pickup product")
            if self.contact.assembly_no.casefold() in {self.part_no.casefold(), self.assembly_no.casefold()}:
                raise ValueError("use a separate drawing number for the contact trial")
        if self.pickup:
            if self.opening_mm is not None or self.reach_mm is not None:
                raise ValueError("pickup derives opening and reach from the registered products")
        elif self.opening_mm is None or self.reach_mm is None:
            raise ValueError("provide both opening and reach, or a pickup study")
        return self


def _each(shape, kind):
    from OCP.TopExp import TopExp_Explorer

    it = TopExp_Explorer(shape, kind)
    while it.More():
        yield it.Current()
        it.Next()


def _mouths(face, diameter):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_WIRE
    from OCP.TopoDS import TopoDS

    outer = BRepTools.OuterWire_s(face)
    for wire in _each(face, TopAbs_WIRE):
        if wire.IsSame(outer):
            continue
        center, angle = None, 0.
        for edge in _each(wire, TopAbs_EDGE):
            curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
            if curve.GetType() != GeomAbs_Circle or abs(2*curve.Circle().Radius()-diameter) > EPS:
                break
            point = curve.Circle().Location().Coord()
            if center is not None and math.dist(center, point) > EPS:
                break
            center = point
            angle += curve.LastParameter()-curve.FirstParameter()
        else:
            if center is not None and abs(angle-math.tau) < EPS:
                yield center


def _seats(shape, sign, diameter):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    for item in _each(shape, TopAbs_FACE):
        face = TopoDS.Face(item)
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        normal = surface.Plane().Axis().Direction().Coord()
        direction = -sign if face.Orientation() == TopAbs_REVERSED else sign
        if math.dist(normal, (0, direction, 0)) > 1e-8:
            continue
        rims = sorted(_mouths(face, diameter))
        if len(rims) == 2 and abs(rims[0][2]-rims[1][2]) < EPS and rims[1][0]-rims[0][0] > diameter:
            yield face, rims


def _interface(solids, diameter):
    pair = []
    for sign in (-1, 1):
        # A through hole may expose identical rings on both sides of its
        # slider. Only an outward seat on a slider wholly on its side counts.
        options = [(i, face, rims) for i, s in enumerate(solids)
                   if min(sign*v[1] for v in _bounds(s)) >= -EPS
                   for face, rims in _seats(s, sign, diameter)]
        if len(options) != 1:
            raise ValueError("expected one unambiguous outward two-hole seat per slider")
        pair.append(options[0])
    (i, _, a), (j, _, b) = pair
    if i == j or any(math.dist((x, -y, z), point) > EPS for (x, y, z), point in zip(a, b)):
        raise ValueError("opposed slider holes must mirror about Y=0")
    tips = [_bounds(solids[k])[0][0] for k in (i, j)]
    if abs(tips[0]-tips[1]) > EPS or tips[0] >= a[0][0]:
        raise ValueError("expected aligned slider tips facing -X")
    return pair, round(tips[0], 6)


def _area(first, second):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    common = BRepAlgoAPI_Common(first, second)
    if not common.IsDone() or common.Shape().IsNull():
        raise ValueError("cannot measure common seat area")
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(common.Shape(), props)
    area = props.Mass()
    if not math.isfinite(area) or area < 0:
        raise ValueError("invalid seat area")
    return area


def _audit(req, solids, pair, fingers):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    rows = []
    for sign, (index, face, rims), finger in zip((-1, 1), pair, fingers, strict=True):
        nearest = BRepExtrema_DistShapeShape(finger, solids[index])
        if not nearest.IsDone() or not nearest.NbSolution():
            raise ValueError("cannot measure slider clearance")
        common = [_common(finger, solid) for solid in solids]
        issues = ["interference"] if any(common) else []
        seats = list(_seats(finger, -sign, req.clearance_mm))
        row = dict(issues=issues, side=sign, nearest_mm=nearest.Value(), overlap_mm3=common)
        if len(seats) != 1:
            issues.append("ambiguous_finger_seat")
        else:
            pad, holes = seats[0]
            error = max(math.hypot(u-x, w-z) for (x, _, z), (u, _, w) in zip(rims, holes))
            gap = sign*(holes[0][1]-rims[0][1])
            area = _area(face, pad) if abs(gap) <= EPS else 0.
            row.update(axis_error_mm=error, face_gap_mm=gap, shared_face_mm2=area)
            if error > EPS:
                issues.append("hole_alignment")
            if abs(gap) > EPS:
                issues.append("seat_gap")
            if area < req.support_mm2:
                issues.append("support_area")
        rows.append(row)
    overlap = _common(*fingers)
    return dict(sides=rows, finger_overlap_mm3=overlap,
                seated=not overlap and not any(r["issues"] for r in rows))


def _blank(params):
    """Independent nominal blank in the local finger frame for preflight."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    p = params
    base = BRepPrimAPI_MakeBox(p["Length"], p["BaseT"], p["WidthZ"]).Shape()
    y = p["BaseT"]+min(0., p["StepIn"])
    nose = BRepPrimAPI_MakeBox(gp_Pnt(0, y, 0), p["Toe"], abs(p["StepIn"]), p["WidthZ"]).Shape()
    op = BRepAlgoAPI_Fuse if p["StepIn"] > 0 else BRepAlgoAPI_Cut
    shape = op(base, nose).Shape()
    if "LandH" in p:
        land = BRepPrimAPI_MakeBox(gp_Pnt(0, y, (p["WidthZ"]-p["LandW"])/2),
                                   p["LandL"], p["LandH"], p["LandW"]).Shape()
        shape = BRepAlgoAPI_Fuse(shape, land).Shape()
    for x in (p["First"], p["First"]+p["Pitch"]):
        axis = gp_Ax2(gp_Pnt(x, 0, p["WidthZ"]/2), gp_Dir(0, 1, 0))
        for dia, depth in ((p["Bore"], p["BaseT"]), (p["Recess"], p["SeatDepth"])):
            if not depth:
                continue
            cut = BRepPrimAPI_MakeCylinder(axis, dia/2, depth).Shape()
            shape = BRepAlgoAPI_Cut(shape, cut).Shape()
    return shape


def _trial_sheet(sheet, boxes):
    """Try 2:1 for small fixtures, preserving a separate right lane for the table."""
    from .detailing import _layout, sheet_dimensions
    from .errors import CadError, SPEC_INVALID
    from .ir.resolve import Box

    bounds = Box(*(value for i in range(3) for value in
                   (min(low[i] for low, _ in boxes), max(high[i] for _, high in boxes))))
    larger = sheet.model_copy(update={"scale": 2.0})
    try:
        _, _, views = _layout(bounds, larger, None, sheet.sheet, kind="assembly", frame_left_mm=25)
    except CadError as exc:
        if exc.code != SPEC_INVALID:
            raise
        return sheet
    width, _ = sheet_dimensions(sheet.sheet, sheet.orientation)
    # Keep 180 mm for the BOM plus its margin, dimensions and balloon leaders.
    if max(v.origin_on_sheet[0]+v.size_mm[0]/2 for v in views) > width-215:
        return sheet
    return larger


def _job(req, p, offsets, boxes):
    hole = (dict(type="counterbore", size=p["Bore"],
                 counterbore=dict(diameter="Recess", depth="SeatDepth"))
            if p["SeatDepth"] else dict(type="simple", size="Bore"))
    part = PartSpec(
        name="StepJaw", title="双孔台阶夹指试件", part_no=req.part_no, material=req.material,
        surface_treatment=req.treatment, parameters=p,
        base=dict(type="extrude", thickness="WidthZ", profile=dict(shape="polygon", points=[
            ["-Length/2", "-BaseT/2"], ["Length/2", "-BaseT/2"], ["Length/2", "BaseT/2"],
            ["Toe-Length/2", "BaseT/2"], ["Toe-Length/2", "BaseT/2+StepIn"],
            ["-Length/2", "BaseT/2+StepIn"]])),
        features=[dict(feature="hole", name="Fix", face="front", depth="through", **hole,
                       positions=[["First-Length/2", "WidthZ/2"], ["First+Pitch-Length/2", "WidthZ/2"]])])
    rotations = (0, 180)
    extra = []
    if req.pickup and req.pickup.land:
        from .jaw_land import land_part
        part = land_part(req, p, hole)
        rotations = (-90, 90)
        extra = [f"端部凸台长 {p['LandL']:g}，宽 {p['LandW']:g}，高 {p['LandH']:g}，宽向居中。",
                 f"基板厚 {p['BaseT']+p['StepIn']:g}，凸台与前端平齐。",
                 f"安装台长 {p['Length']-p['Toe']:g}，宽 {p['WidthZ']:g}，与后端平齐。"]
    drawing = DrawingSpec(
        model=part.name, sheet="A3", orientation="landscape", projection="first_angle", scale=4,
        views=[dict(type=v) for v in ("front", "top", "left", "iso")], sections="none",
        title_block=dict(designer="AI", revision="01", Quantity="2"),
        notes=["几何试装，禁止投产或带载。", "同件两只，另一只绕长轴翻转半周。",
               "安装面须贴合，核对孔距和台阶避让。", "紧固及驱动选型另核。", *extra])
    assembly = AssemblySpec(
        name="JawFitTrial", title="双指安装面试装", part_no=req.assembly_no,
        components=[dict(id="Drive", source="file:"+Path(req.drive.native).name,
                         place=dict(to="ASM.CS_Origin", mode="fixed"))]+[
            dict(id=key, source="part:StepJaw",
                 place=dict(to="ASM.CS_Origin", offset=offset, rotate=[angle, 0, 0], mode="fixed"))
            for key, angle, offset in zip(("Minus", "Plus"), rotations, offsets)])
    opening = req.opening_mm if not req.pickup else None
    notes = ["双指与气爪几何试装，禁止投产及带载。", "仅示导出姿态，未装工件及紧固件。"]
    if opening is not None:
        notes.append(f"名义净开口 {opening:g}，另核行程及限位。")
    else:
        notes.append("产品接触位另核，不以图示位置夹持。")
    assembly_sheet = DrawingSpec(
        model=assembly.name, sheet="A2", projection="first_angle", sections="none",
        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
        title_block=dict(designer="AI", revision="01"), notes=notes,
        bom_table=True, balloons=True, balloon_view="top")
    assembly_sheet = _trial_sheet(assembly_sheet, boxes)
    return dict(part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"),
                assembly=assembly.model_dump(mode="json"), assembly_drawing=assembly_sheet.model_dump(mode="json"),
                rules=summarize(check_part(resolve_part(part))))


def _expected_finger(p):
    from .ir.assembly_resolve import translate

    frame = translate(-p["Length"]/2, -p["BaseT"]/2, 0)[:3]
    if "LandH" in p:
        frame = [[1, 0, 0, -p["Length"]/2], [0, 0, -1, p["WidthZ"]/2], [0, 1, 0, 0]]
    return _mounted(_blank(p), frame)


def verify_jaws(request, report, solids, finger, records, *, products=None):
    """Compare the native trial to the proposal, even if it has no interferences."""
    from .ir.assembly_resolve import invert_rigid, matmul
    from .learn.jaw_readback import match_jaw_trial
    from .learn.step_pair import _volume

    if "trial" not in report:
        raise ValueError("resolve the proposed jaw fit before binding a readback")
    capture = request.readback
    base = Path(request.drive.native).name
    pad = Path(capture.finger.native).name
    if (pad.casefold() != "stepjaw.sldprt" or base.casefold() == pad.casefold()
            or (request.drive.native_sha256, request.drive.configuration)
            == (capture.finger.native_sha256, capture.finger.configuration)):
        raise ValueError("expected a distinct StepJaw trial file")
    components = [dict(row, source="file:"+pad) if row["source"] == "part:StepJaw" else row
                  for row in report["trial"]["assembly"]["components"]]
    names, digest, parts = match_jaw_trial(
        components, capture, records, dict(Drive=request.drive, Minus=capture.finger, Plus=capture.finger),
        dict(Drive=solids, Minus=[finger], Plus=[finger]))
    check = records["interference"]
    inverse = invert_rigid(parts[names["Drive"]][2])
    fingers = [_mounted(finger, matmul(inverse, parts[names[k]][2])[:3]) for k in ("Minus", "Plus")]
    seats, tip = _interface(solids, request.mouth_mm)
    fit = _audit(request, solids, seats, fingers)
    p = report["parameters"]
    expected = _expected_finger(p)
    common = _common(finger, expected)
    missing, extra = _volume(expected)-common, _volume(finger)-common
    if max(abs(missing), abs(extra)) > EPS:
        report["issues"].append("finger_geometry")
    if check["count"] or not fit["seated"]:
        report["issues"].append("mounted_fit")
    if request.pickup and not report["issues"]:
        # Use the measured mounting transforms and re-exported fingers for
        # this independent check. Keep the original planning data intact.
        measured = dict(parameters=p, pickup=size_pickup(request, tip, products or {}, center=seats[0][2][0][2]),
                        slider_tip_x_mm=tip, issues=[])
        check_pickup(request, measured, solids, seats, fingers, products)
        fit["pickup"] = measured["pickup"]
        if measured["issues"]:
            report["issues"].append("mounted_pickup")
    if report["issues"]:
        report.pop("trial")
        report.pop("contact", None)
    report["readback"] = dict(assembly_sha256=digest, occurrences=names, exact_interferences=check["count"],
                              missing_mm3=max(0., missing), extra_mm3=max(0., extra), fit=fit,
                              matched=not report["issues"], source=capture.model_dump(mode="json"))
    # Retain the measured placements for local changeover checks only.
    return fingers


@screening_only
def design_jaws(req, solids, observed=None, *, products=None):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .stepped_joint import _rigid_matrix

    if Path(req.drive.native).name.casefold() == "stepjaw.sldprt":
        raise ValueError("source name conflicts with StepJaw")
    pair, tip = _interface(solids, req.mouth_mm)
    (x1, y, z), (x2, _, _) = pair[0][2]
    pickup = size_pickup(req, tip, products or {}, center=z) if req.pickup else None
    reach = pickup["reach_mm"] if pickup else req.reach_mm
    opening = pickup["opening_mm"] if pickup else req.opening_mm
    start = tip-reach
    params = dict(Length=x2+req.tail_mm-start, First=x1-start, Pitch=x2-x1,
                  Toe=reach-req.shoulder_gap_mm, StepIn=-y-opening/2,
                  BaseT=req.thickness_mm, WidthZ=req.width_mm, Bore=req.clearance_mm,
                  Recess=req.seat_mm, SeatDepth=req.depth_mm or 0.)
    if pickup and "land" in pickup:
        land = pickup["land"]
        params.update(LandL=land["length_mm"], LandW=land["width_mm"], LandH=land["height_mm"])
        params["StepIn"] -= land["height_mm"]
    p = {k: round(v, 6) for k, v in params.items()}
    issues = []
    report = dict(issues=issues, basis=req.basis, drive=req.drive.model_dump(mode="json"),
                  slider_tip_x_mm=tip, seats_mm=[rims for _, _, rims in pair], parameters=p,
                  static_only=True, production_release=False, purchase_authorized=False, motion_authorized=False,
                  unresolved=["另核螺纹、紧固件、全行程、真实承压、夹力、失压防坠与工件接触。"])
    if req.observation:
        obs = req.observation
        mounted = [_mounted(observed, _rigid_matrix(pose)[:3]) for pose in (obs.minus, obs.plus)]
        report["observation"] = dict(**_audit(req, solids, pair, mounted), source=obs.model_dump(mode="json"))
    if pickup:
        report["pickup"] = pickup
        if pickup["issues"]:
            issues.append("pickup")
        if p["BaseT"]+p["StepIn"] < req.pickup.min_tip_mm:
            issues.append("tip_stock")
    if "LandH" in p and (p["LandL"] >= p["Toe"] or p["StepIn"] >= 0
                         or min(p["LandL"], p["LandW"], p["LandH"]) <= 0):
        issues.append("land_geometry")
    if p["Toe"] <= 0 or not p["StepIn"] or (not pickup and p["StepIn"] < 0):
        issues.append("inward_step")
    if not req.mouth_mm <= p["Bore"] < p["Recess"]:
        issues.append("bore")
    radius = p["Recess"]/2
    margins = dict(between=p["Pitch"]-2*radius, front=p["First"]-p["Toe"]-radius,
                   rear=p["Length"]-p["First"]-p["Pitch"]-radius, side=p["WidthZ"]/2-radius,
                   floor=p["BaseT"]-p["SeatDepth"], shoulder=radius-p["Bore"]/2)
    if not p["SeatDepth"]:
        margins.update(hole_end=p["Length"]-p["First"]-p["Pitch"]-p["Bore"]/2,
                       hole_spacing=p["Pitch"]-p["Bore"])
    report["webs_mm"] = {k: round(v, 7) for k, v in margins.items()}
    issues.extend(k for k, v in report["webs_mm"].items() if v < req.web_mm)
    if issues:
        return report
    blank = _blank(p)
    offsets = [[start, sign*(-y+p["BaseT"]), z+sign*p["WidthZ"]/2] for sign in (-1, 1)]
    fingers = [_mounted(blank, [[1, 0, 0, x], [0, s, 0, v], [0, 0, s, w]])
               for s, (x, v, w) in zip((1, -1), offsets)]
    report["fit"] = fit = _audit(req, solids, pair, fingers)
    access = []
    for sign, (_, _, rims) in zip((-1, 1), pair):
        for x, position, w in rims:
            axis = gp_Ax2(gp_Pnt(x, position+sign*p["BaseT"], w), gp_Dir(0, sign, 0))
            envelope = BRepPrimAPI_MakeCylinder(axis, radius, req.access_mm).Shape()
            access.append(sum(_common(envelope, s) for s in [*solids, *fingers]))
    report["access_overlap_mm3"] = access
    if any(access):
        issues.append("access")
    if not fit["seated"]:
        issues.append("fit")
    if pickup and not issues:
        check_pickup(req, report, solids, pair, fingers, products)
    if issues:
        return report
    # Centre the root rectangle so its corner does not coincide with the
    # sketch origin. Apply the same datum change after the second jaw flips.
    datum = [[x+p["Length"]/2, v+s*p["BaseT"]/2, w] for s, (x, v, w) in zip((1, -1), offsets)]
    if "LandH" in p:
        datum = [[x+p["Length"]/2, v, z] for x, v, _ in offsets]
    trial = _job(req, p, datum, [_bounds(shape) for shape in [*solids, *fingers]])
    report["rules"] = trial.pop("rules")
    if report["rules"]["passed"]:
        report["trial"] = trial
        if req.contact:
            plan_contact(req, report, solids, pair)
    else:
        issues.append("part_rules")
    return report

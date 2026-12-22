"""Trial hole-pattern board for a row of interchangeable two-pilot modules."""
import math
from decimal import Decimal, ROUND_CEILING
from typing import Literal

from pydantic import Field, StrictInt, model_validator

from .channel_network import ChannelNetwork
from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .product_row import ProductRow
from .receiver_bank import ReceiverBank
from .riser_stack import RiserStack
from .row_traverse import RowTraverse, screen_traverse
from .row_drive import AxisStudy
from .rules import check_part, summarize
from .slot_layout import Allowance
from .standards import clearance, counterbore


class BoardStep(Strict):
    file: Label
    sha256: Digest


class ModuleEnd(BoardStep):
    outward: Literal["+x", "-x", "+y", "-y", "+z", "-z"]


class ModuleBoard(Strict):
    basis: Label
    part_no: Label
    material: Label
    surface_treatment: Label | None = None
    active: StrictInt | None = Field(None, ge=2, le=24)
    interfaces: list[ModuleEnd] = Field(min_length=1, max_length=8)
    envelope_x_mm: Distance | None = Field(None, description="以双孔中点为中心的整组工作包络全宽，沿排列方向")
    envelope_y_mm: Distance | None = Field(None, description="以双孔中点为中心的整组工作包络全宽，沿双孔连线")
    product_row: ProductRow | None = None
    traverse: RowTraverse | None = None
    channel_network: ChannelNetwork | None = None
    drive: AxisStudy | None = None
    receiver_bank: ReceiverBank | None = None
    min_gap_mm: Distance
    gap_loss_mm: Allowance
    pitch_increment_mm: Distance
    end_margin_mm: Distance
    min_web_mm: Distance
    web_loss_mm: Allowance
    thickness_mm: Distance
    max_length_mm: Distance
    max_width_mm: Distance
    built: BoardStep | None = None
    stack: RiserStack | None = None

    @model_validator(mode="after")
    def layout_inputs(self):
        if self.channel_network and (not (self.traverse or self.drive)
                                     or self.active is not None and len(self.channel_network.allowed) != self.active):
            raise ValueError("channel network needs one row per active station and a traverse or drive study")
        if self.receiver_bank and not (self.drive and self.drive.payload_from_steps and self.drive.transfer
                                       and self.drive.transfer.lift and self.product_row
                                       and self.product_row.rest and self.stack):
            raise ValueError("receiver bank requires a complete lift, transfer and supported product row")
        if self.drive and self.drive.payload_from_steps and not self.product_row:
            raise ValueError("STEP payload requires a registered product row")
        if self.drive and self.drive.transfer and self.product_row.offsets_xy_mm:
            raise ValueError("horizontal transfer requires a fixed product pose in transit")
        if self.drive and self.traverse:
            raise ValueError("choose either a fixed traverse profile or drive candidates")
        if (self.envelope_x_mm is None) != (self.envelope_y_mm is None):
            raise ValueError("supply both working spans or derive both from products")
        if self.product_row is None and (self.envelope_x_mm is None or self.active is None):
            raise ValueError("explicit count and working spans required without product_row")
        return self


def measure_end(data, outward):
    """Require two complete blind pilot walls on one extreme plane, not just two circles."""
    from .learn.step_face_fit import measure_face
    from .learn.step_scene import _local_geometry
    from .learn.step_pair import _bounds, _read, _volume_center

    rims, walls = _local_geometry(data)
    body = _read(data)
    low, high = _bounds(body)
    n = "xyz".index(outward[1])
    sign = 1 if outward[0] == "+" else -1
    plane = (high if sign > 0 else low)[n]
    ends = [w for (point, axis, _), w in zip(rims, walls, strict=True)
            if abs(point[n] - plane) < 1e-6 and abs(abs(axis[n]) - 1) < 1e-6]
    if len(ends) != 2 or ends[0]["face"] != ends[1]["face"] or not all(w["pilot"] for w in ends):
        pilots = sum(bool(w["pilot"]) for w in ends)
        faces = len({w["face"] for w in ends})
        raise ValueError(f"{outward} 端面识别到 {len(ends)} 个圆口、{pilots} 个带钻尖盲孔，分属 {faces} 个平面。"
                         "需要同一极端平面的两个带钻尖盲孔。请核对法向、孔底及 STEP 拓扑，不能仅凭圆口推断底孔或螺纹")
    face = measure_face(data, ends[0]["face"])
    if face["outward"][n] != sign or any(abs(w["pilot"]["inward"][n] + sign) > 1e-6 for w in ends):
        raise ValueError("invalid pilot orientation")
    a, b = face["centers_mm"]
    y = "xyz".index(face["axis"])
    x = 3 - n - y
    center = [(i+j)/2 for i, j in zip(a, b)]
    span = [2*max(center[k]-low[k], high[k]-center[k]) for k in (x, y)]
    volume, centroid = _volume_center(body)
    return dict(face=face, volume_mm3=volume, centroid_mm=centroid, symmetric_span_mm=span,
                pair_pitch_mm=abs(a[y]-b[y]),
                tip_angles_deg=[w["pilot"]["tip"]["angle_deg"] for w in ends],
                total_depths_mm=[w["pilot"]["total_depth_mm"] for w in ends],
                straight_depths_mm=[w["pilot"]["straight_depth_mm"] for w in ends])


def _up(value, increment):
    return (value/increment).to_integral_value(rounding=ROUND_CEILING) * increment


def _check_board(built, length, width, height, diameter, centers, seat=None, *, passages=None):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .learn.step_sections import _compare_solid

    expected = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, height).Solid()
    for x, y in centers:
        axis = gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1))
        tool = BRepPrimAPI_MakeCylinder(axis, diameter/2, height+2).Solid()
        cut = BRepAlgoAPI_Cut(expected, tool)
        if not cut.IsDone() or cut.Shape().IsNull():
            raise ValueError("reference through hole failed")
        expected = cut.Shape()
        if seat:
            axis = gp_Ax2(gp_Pnt(x, y, height-seat[1]), gp_Dir(0, 0, 1))
            cut = BRepAlgoAPI_Cut(expected, BRepPrimAPI_MakeCylinder(axis, seat[0]/2, seat[1]+1).Solid())
            if not cut.IsDone() or cut.Shape().IsNull():
                raise ValueError("reference counterbore failed")
            expected = cut.Shape()
    if passages:
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone

        r = passages["diameter_mm"]/2
        level = height-passages["straight_depth_mm"]
        for x, y in passages["centers_mm"]:
            axis = gp_Ax2(gp_Pnt(x, y, level), gp_Dir(0, 0, 1))
            wall = BRepPrimAPI_MakeCylinder(axis, r, height+1).Solid()
            axis = gp_Ax2(gp_Pnt(x, y, 0), gp_Dir(0, 0, 1))
            cone = BRepPrimAPI_MakeCone(axis, passages["exit_diameter_mm"]/2, r, level).Solid()
            for tool in (wall, cone):
                cut = BRepAlgoAPI_Cut(expected, tool)
                if not cut.IsDone() or cut.Shape().IsNull():
                    raise ValueError("reference panel passage failed")
                expected = cut.Shape()
    return _compare_solid(built, expected)


def apply_clearance(layout, job, board, site, built):
    """Bind the trial clearance to the part, the hole table and the measured export."""
    diameter = site.clearance_diameter_mm
    seat = (layout["seat_diameter_mm"], layout["seat_depth_mm"])
    # The unchanged recess is wider than every allowed clearance. It still governs the outside web.
    if not layout["diameter_mm"] <= diameter < seat[0]:
        raise ValueError("clearance must remain inside the existing seat")
    if diameter != layout["diameter_mm"]:
        part = job["part"]
        part["parameters"]["Bore"] = diameter
        part["features"][0].update(size=diameter, counterbore=dict(diameter=seat[0], depth=seat[1]))
        spec = PartSpec.model_validate(part)
        job["part"] = spec.model_dump(mode="json")
        layout["diameter_mm"] = diameter
        layout["checks"] = summarize(check_part(resolve_part(spec)))
        if not layout["checks"]["passed"]:
            layout["issues"].append("part_rules")
    if built is not None:
        layout["export_check"] = _check_board(built, layout["length_mm"], layout["width_mm"],
                                              board.thickness_mm, diameter, layout["centers_mm"], seat)
        if not layout["export_check"]["matched"]:
            layout["issues"].append("export_mismatch")


def plan_board(request, report, ends, built=None):
    board = request.board
    study = report["service"]
    if not study or not ends or len(ends) != len(board.interfaces):
        raise ValueError("a module board requires cyclic service and all interfaces")
    issues = []
    result = dict(interfaces=ends, assumptions=board.model_dump(mode="json"), issues=issues,
                  thread_verified=False, installation_verified=False, production_release=False)
    report.update(board=result, jobs=[])
    report["unresolved"].append("核对板只投影名义孔位，另核实每组接口、工作包络、换型、基准和极限偏差")
    if not any(t["active"] == board.active and t["within_limit"] for t in study["trials"]):
        issues.append("capacity")
    if report["flow_diagram"] is not None:
        flow = report["flow_diagram"]
        if not flow["routes"] or flow["matches_explicit_topology"] is False:
            issues.append("route_conflict")
    diameters = [v for e in ends for v in e["face"]["diameters_mm"]]
    pairs = [e["pair_pitch_mm"] for e in ends]
    if max(pairs)-min(pairs) > 1e-6 or max(diameters)-min(diameters) > 1e-6:
        issues.append("interface_mismatch")
    if any(e["symmetric_span_mm"][0] > board.envelope_x_mm + 1e-6 or
           e["symmetric_span_mm"][1] > board.envelope_y_mm + 1e-6 for e in ends):
        issues.append("envelope")
    if issues:
        return

    def mm(value):
        return Decimal(str(value))

    dx = _up(mm(board.envelope_x_mm) + mm(board.min_gap_mm) + mm(board.gap_loss_mm),
             mm(board.pitch_increment_mm))
    if bank := board.receiver_bank:
        required = mm(bank.width_mm)+mm(bank.gap_mm)+mm(bank.gap_loss_mm)
        old = dx
        dx = max(dx, _up(required, mm(board.pitch_increment_mm)))
        result["receiver_bank"] = dict(original_pitch_mm=float(old), required_pitch_mm=float(required),
                                       net_gap_mm=float(dx-mm(bank.width_mm)-mm(bank.gap_loss_mm)),
                                       original_gap_mm=float(old-mm(bank.width_mm)-mm(bank.gap_loss_mm)),
                                       axis_count=bank.cells*board.active, installation_verified=False)
    dy, d = mm(round(pairs[0], 6)), mm(round(diameters[0], 6))
    length = dx*(board.active-1) + mm(board.envelope_x_mm) + 2*mm(board.end_margin_mm)
    width = mm(board.envelope_y_mm) + 2*mm(board.end_margin_mm)
    fit = board.stack.fastening if board.stack else None
    seat = None
    if fit:
        seat = counterbore(fit.thread)
        result.update(pilot_mm=float(d), seat_diameter_mm=seat[0], seat_depth_mm=seat[1])
        d = mm(clearance(fit.thread))
        if mm(board.thickness_mm) - mm(seat[1]) <= mm(fit.screws.grip_error_mm):
            issues.append("seat_depth")
    span = mm(seat[0]) if seat else d
    net = min(dx-span, dy-span, (length-dx*(board.active-1)-span)/2, (width-dy-span)/2) - mm(board.web_loss_mm)
    if net < mm(board.min_web_mm) or d <= 0:
        issues.append("web")
    if length > mm(board.max_length_mm) or width > mm(board.max_width_mm):
        issues.append("space")
    centers = [[float(dx*(2*i-board.active+1)/2), float(s*dy/2)] for i in range(board.active) for s in (-1, 1)]
    result.update(length_mm=float(length), width_mm=float(width), pitch_mm=float(dx), pair_pitch_mm=float(dy),
                  net_web_mm=float(net), net_gap_mm=float(dx-mm(board.envelope_x_mm)-mm(board.gap_loss_mm)),
                  diameter_mm=float(d), centers_mm=centers)
    if board.traverse:
        travel = result["traverse"] = screen_traverse(board.traverse, dx, board.active, study, board.channel_network)
        issues.extend(travel["issues"])
        report["unresolved"].append("按单轴逐站停稳试算，复核跨站许可、运动净空、负载下加减速与实测节拍")
    if issues:
        return
    if built is not None and not (fit and fit.clearance_search):
        result["export_check"] = _check_board(built, float(length), float(width), board.thickness_mm,
                                              float(d), centers, seat)
        if not result["export_check"]["matched"]:
            issues.append("export_mismatch")
            return
    part = PartSpec(name="ModuleBoard", part_no=board.part_no, title="多工位孔位核对板", material=board.material,
                    surface_treatment=board.surface_treatment,
                    parameters=dict(Stations=board.active, Pitch=float(dx), PairGap=float(dy), Bore=float(d),
                                    Length=float(length), Width=float(width), Thick=board.thickness_mm),
                    base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Length",
                                                                                            height="Width")),
                    features=[dict(feature="hole", name="Pattern", type="counterbore" if fit else "simple",
                                   face="top", size=fit.thread if fit else "Bore",
                                   pattern=dict(kind="grid", nx="Stations", ny=2, dx="Pitch", dy="PairGap",
                                                origin=["-(Stations-1)*Pitch/2", "-PairGap/2"]))])
    result["checks"] = summarize(check_part(resolve_part(part)))
    if not result["checks"]["passed"]:
        issues.append("part_rules")
        return
    drawing = DrawingSpec(model=part.name, name=part.name + "_Holes", sheet="A3", orientation="landscape",
                          hole_table=True, title_block=dict(Project=request.project, revision=request.revision,
                                                           designer="AI", Quantity="1", QuantityLayout="GBAboveDescription"),
                          notes=["沉孔朝外，试装禁投产。" if fit else "仅核对名义孔位，禁止投产。"]).for_ai()
    report["jobs"].append(dict(part=part.model_dump(mode="json"), drawing=drawing.planning_payload()))

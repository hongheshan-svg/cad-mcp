"""Invert a pair of symmetric jaw datums into four identical radial test plates."""
import math
from fractions import Fraction

from pydantic import Field

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .materials import model_density
from .product_family import Allowance
from .rules import check_part, summarize


class PadEndRelief(Strict):
    basis: Label = Field(description="夹指端可缩短的依据，支承、紧固件和工具空间须单独核实")
    reserve_mm: Distance = Field(description="极限外廓以外仍需保留的径向间隙")
    head_clearance_mm: Distance = Field(description="含装配、工具和加工偏差的指端头部外缘至板端净距")
    bearing_land_mm: Distance = Field(description="从夹指孔列中心向外所需最小贴合长度，含偏差")


class JawBridge(Strict):
    relief: PadEndRelief | None = None
    basis: Label = Field(description="四个同面径向滑座。两组横向孔列，连接板下表面与指顶贴合。记录安装、误差和质量依据")
    part_no: Label
    revision: Label
    material: Label
    surface_treatment: Label
    open_row_radius_mm: Distance = Field(description="全开时中心到滑座孔列的名义半径，非滑座外沿")
    stroke_upper_mm: Distance = Field(description="每侧向内最大实际行程，含越程。与可用行程下界分别核查")
    drive_pitch_mm: Distance
    drive_rows_mm: Distance | None = Field(default=None, description="四孔滑座沿径向的排距。双孔留空")
    drill_mm: Distance
    seat_mm: Distance
    seat_depth_mm: Distance
    head_diameter_mm: Distance = Field(description="含装配偏差和间隙的最小沉孔直径")
    head_height_mm: Distance = Field(description="含垫片和公差的最小沉孔深度，头部不得突出板下表面")
    pad_pitch_mm: Distance
    pad_bore_mm: Distance
    pad_setback_mm: Distance = Field(description="沿径向由内夹面到夹指安装孔列的距离")
    pad_head_radius_mm: Distance = Field(description="指端紧固件含偏差占用半径")
    wall_mm: Distance = Field(description="计入加工偏差的最小孔边、孔间和沉孔底余厚")
    thickness_mm: Distance
    increment_mm: Distance = Field(description="外缘留边及孔列间距取整步长")
    clearance_mm: Distance = Field(description="两相邻连接板最小净距")
    face_error_mm: Allowance = Field(description="含开口、滑座、连接板、装夹和指面全部偏差的单侧误差，已计入需求开度和行程")
    envelope_error_mm: Allowance = Field(description="每个方向的总外廓误差，包括滑座与连接板位置和尺寸偏差")
    radial_limit_mm: Distance = Field(description="板角到中心的最大允许半径")
    mass_allowance_kg: Allowance = Field(description="相对名义实心板质量的附加上界，含正偏差与密度波动，不含另计的夹指和紧固件")


def _q(v):
    return Fraction(str(v))


def _job(b, width, length, span, shift):
    # The plate origin is at the new blank centre. Move both rows together.
    offset = dict(RowShift=float(shift)) if shift else {}
    drive_y = "RowShift-Span/2" if shift else "-Span/2"
    pad_y = "RowShift+Span/2" if shift else "Span/2"
    if b.drive_rows_mm:
        offset["RowPitch"] = b.drive_rows_mm
        drive_y += "-RowPitch/2"
    part = PartSpec(
        name="JawBridge", title="夹指径向接板试件", part_no=b.part_no, material=b.material,
        surface_treatment=b.surface_treatment,
        parameters=dict(Width=float(width), Length=float(length), Thick=b.thickness_mm,
                        Span=float(span), DrivePitch=b.drive_pitch_mm, PadPitch=b.pad_pitch_mm, **offset),
        base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Width", height="Length")),
        features=[
            dict(feature="hole", name="Drive", type="counterbore", face="top", size=b.drill_mm, depth="through",
                 counterbore=dict(diameter=b.seat_mm, depth=b.seat_depth_mm),
                 pattern=dict(kind="grid", origin=["-DrivePitch/2", drive_y], nx=2, ny=2 if b.drive_rows_mm else 1,
                              dx="DrivePitch", dy="RowPitch" if b.drive_rows_mm else 0)),
            dict(feature="hole", name="Pad", type="simple", face="top", size=b.pad_bore_mm, depth="through",
                 pattern=dict(kind="grid", origin=["-PadPitch/2", pad_y], nx=2, ny=1, dx="PadPitch", dy=0))])
    checks = summarize(check_part(resolve_part(part)))
    sheet = DrawingSpec(model=part.name, sheet="A3", sections="auto",
                        views=[dict(type=t) for t in ("front", "top", "left", "iso")],
                        title_block=dict(revision=b.revision, Quantity="4", QuantityLayout="GBAboveDescription"),
                        notes=["仅核接口，禁止投产及起吊。", "沉孔面朝工件，沉孔端接滑座。",
                               "四件沿径向布置，安装后复核开度。"]).for_ai()
    return checks, dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload())


def _pad_end(b, edge, grid, station, half_width):
    """Trim only the pad end. Retain the largest land on the grid that fits."""
    relief = b.relief
    limit = _q(b.radial_limit_mm)
    if relief is None:
        return edge, [], None

    required = limit-_q(relief.reserve_mm)
    minimum = max(_q(b.pad_bore_mm)/2+_q(b.wall_mm),
                  _q(b.pad_head_radius_mm)+_q(relief.head_clearance_mm),
                  _q(relief.bearing_land_mm))
    first, last = math.ceil(minimum/grid), math.floor(edge/grid)

    def fits(count):
        return required > 0 and (station+count*grid)**2+half_width**2 <= required**2

    problems = []
    if first > last:
        problems.append("pad_land")
    elif not fits(first):
        problems.append("radial_reserve")
    else:
        while first < last:
            mid = (first+last+1)//2
            if fits(mid):
                first = mid
            else:
                last = mid-1
    selected = edge if problems else first*grid
    return selected, problems, dict(
        basis=relief.basis, requested_mm=relief.reserve_mm, original_edge_mm=float(edge),
        original_margin_mm=float(limit)-math.hypot(station+edge, half_width),
        minimum_edge_mm=float(minimum), pad_edge_mm=float(selected), trim_mm=float(edge-selected),
        bore_wall_mm=float(selected-_q(b.pad_bore_mm)/2),
        head_clearance_mm=float(selected-_q(b.pad_head_radius_mm)))


def plan_bridge(b, opening, stroke, usable):
    """Use the smallest grid span. Increasing it can only worsen closure and outer reach."""
    grid = _q(b.increment_mm)

    def up(n):
        return math.ceil(n/grid)*grid

    radius, setback, travel = map(_q, (b.open_row_radius_mm, b.pad_setback_mm, b.stroke_upper_mm))
    p, s, wall = map(_q, (b.drive_pitch_mm, b.pad_pitch_mm, b.wall_mm))
    seat, bore, head = map(_q, (b.seat_mm, b.pad_bore_mm, b.pad_head_radius_mm))
    thick, depth = map(_q, (b.thickness_mm, b.seat_depth_mm))
    # Preserve drive-side margins around the innermost row.
    rows = _q(b.drive_rows_mm or 0)
    edge = up(max(seat/2, bore/2, head)+wall)
    width = 2*up(max(p/2+seat/2, s/2+max(bore/2, head))+wall)
    minimum = opening/2+setback-radius
    maximum = minimum+usable-stroke
    span = up(max(minimum, rows/2+seat/2+max(bore/2, head)+wall))
    actual = 2*(radius+span-setback)
    error = _q(b.envelope_error_mm)
    drive_edge = edge+rows/2
    inner = radius-travel-drive_edge-error
    half_width = width/2+error
    pad_edge, problems, relief = _pad_end(b, edge, grid, radius+span+error, half_width)
    shift = (drive_edge-pad_edge)/2
    length = span+drive_edge+pad_edge
    outer = radius+span+pad_edge+error
    gap = _q(b.clearance_mm)
    issues = problems+[k for k, fail in (
        ("travel_bounds", travel < usable),
        ("opening_window", span > maximum),
        ("overtravel", actual/2 <= travel+_q(b.face_error_mm)),
        ("seat", seat <= _q(b.drill_mm) or seat < _q(b.head_diameter_mm) or depth < _q(b.head_height_mm)),
        ("seat_floor", thick-depth < wall),
        ("drive_web", p-seat < wall or bool(rows and rows-seat < wall)),
        ("pad_web", s-bore < wall or 2*head > s or 2*head < bore),
        ("adjacent_bridge", inner <= half_width or 2*(inner-half_width)**2 < gap**2),
        ("outer_corner", outer**2+half_width**2 > _q(b.radial_limit_mm)**2),
    ) if fail]
    mass = width*length*thick*_q(model_density(b.material, None))/10**9+_q(b.mass_allowance_kg)
    report = dict(basis=b.basis, issues=issues, span_window_mm=[float(minimum), float(maximum)],
                  span_mm=float(span), plate_height_mm=b.thickness_mm, width_mm=float(width), length_mm=float(length),
                  installed_opening_mm=float(actual), inner_radius_mm=float(inner),
                  adjacent_gap_mm=math.sqrt(2)*max(0., float(inner-half_width)),
                  outer_radius_mm=math.hypot(outer, half_width), mass_upper_kg=math.ceil(mass*10**6)/10**6,
                  production_release=False, motion_authorized=False)
    if rows:
        report["mount"] = dict(across_mm=b.drive_pitch_mm, rows_mm=float(rows), row_shift_mm=float(shift),
                               hole_count=4)
    if relief is not None:
        report["relief"] = dict(relief, margin_mm=b.radial_limit_mm-report["outer_radius_mm"],
                                row_shift_mm=float(shift))
    if not issues:
        checks, job = _job(b, width, length, span, shift)
        report["checks"] = checks
        if checks["passed"]:
            report["trial_job"] = job
        else:
            issues.append("part_rules")
    return report, actual, mass


def drive_shift(report):
    return report.get("mount", report.get("relief", {})).get("row_shift_mm", 0)


def _reference_plate(b, report):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    w, l, h = report["width_mm"], report["length_mm"], b.thickness_mm
    span = report["span_mm"]
    shift = drive_shift(report)
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-w/2, -l/2, 0), w, l, h).Solid()
    slots = [(b.pad_pitch_mm, span/2, b.pad_bore_mm, -1)]
    rows = (-b.drive_rows_mm/2, b.drive_rows_mm/2) if b.drive_rows_mm else (0.,)
    for y in rows:
        slots.extend([(b.drive_pitch_mm, -span/2+y, b.drill_mm, -1),
                      (b.drive_pitch_mm, -span/2+y, b.seat_mm, h-b.seat_depth_mm)])
    for pitch, pos, diameter, start in slots:
        for sign in (-1, 1):
            axis = gp_Ax2(gp_Pnt(sign*pitch/2, pos+shift, start), gp_Dir(0, 0, 1))
            tool = BRepPrimAPI_MakeCylinder(axis, diameter/2, h+1-start).Solid()
            plate = BRepAlgoAPI_Cut(plate, tool).Shape()
    return plate


def check_centered_bridges(b, report, plate, centered, alignment, pad_height):
    """Virtual placement only. No template, catalog or physical assembly inferred."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    from .ir.assembly_resolve import matmul, rotate_xyz, translate
    from .learn.step_pair import _common, _mounted
    from .learn.step_sections import _compare_solid

    geometry = _compare_solid(plate, _reference_plate(b, report))
    if not geometry["matched"]:
        raise ValueError("export does not match the bridge seats, bores or outline")
    parts, solids = centered
    capture = alignment["capture_check"]
    if not capture["matched"]:
        raise ValueError("verify the centering assembly first")
    positions = capture["occurrences"]
    origin, = [p["origin_mm"] for p in positions if p["role"] == "cup"
               and p["station"] == alignment["pose"]["station"]]
    mounted = {p["name"]: _mounted(solids[p["role"]], parts[p["name"]][2][:3]) for p in positions}
    bridges, poses, pairs, issues = [], [], [], []
    for pad in positions:
        if pad["role"] != "finger":
            continue
        x, y, z = pad["origin_mm"]
        dx, dy = x-origin[0], y-origin[1]
        radius = math.hypot(dx, dy)
        pad_y = report["span_mm"]/2+drive_shift(report)
        if radius <= pad_y or min(abs(dx), abs(dy)) > 1e-6:
            raise ValueError("expected cardinal finger positions and outward pad ends")
        # Local +Y points outward and local +Z points down toward the cup.
        scale = pad_y/radius
        base = translate(x-dx*scale, y-dy*scale, z+pad_height+b.thickness_mm)
        frame = matmul(base, rotate_xyz(0, 180, math.degrees(math.atan2(-dx, dy))))
        item = _mounted(plate, frame[:3])
        poses.append(dict(pad=pad["name"], transform_mm=frame))
        others = [("assembly", name, obj) for name, obj in mounted.items()]
        others.extend(("bridge", name, obj) for name, obj in bridges)
        for role, name, obj in others:
            volume = _common(item, obj)
            query = BRepExtrema_DistShapeShape(item, obj)
            if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
                raise ValueError("unresolved bridge clearance")
            gap = query.Value()
            contact = role == "assembly" and name == pad["name"]
            if not 0 <= volume <= 1e-6:
                issues.append("overlap")
            if contact and not 0 <= gap <= 1e-6:
                issues.append("mount_gap")
            if not contact and gap < b.clearance_mm-1e-6:
                issues.append("clearance")
            pairs.append(dict(bridge_at=pad["name"], other=name, role=role,
                              volume_mm3=volume, gap_mm=gap, intended_contact=contact))
        bridges.append((pad["name"], item))
    if len(poses) != 4:
        raise ValueError("expected four verified pads")
    return dict(geometry=geometry, matched=not issues, issues=sorted(set(issues)), poses=poses,
                pairs=pairs, virtual_only=True, native_assembly_verified=False)

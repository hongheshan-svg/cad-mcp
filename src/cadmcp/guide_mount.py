"""Derive a common guide, a tapped support and a four-position gauge assembly."""
from decimal import Decimal, ROUND_CEILING
from itertools import combinations, product
import math

from pydantic import Field

from .clearance_search import ClearanceSearch, search_clearance
from .counterbore_joint import CounterboreJoint, ScrewScreen, gauge_solid, plan_counterbore_joint
from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly import MountingSite
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .rules import check_part
from .slot_layout import Allowance
from .standards import clearance, counterbore, ext_thread, tap_drill


class GuideMount(Strict):
    basis: Label
    base_part_no: Label
    assembly_part_no: Label
    base_material: Label
    base_length_mm: Distance
    base_width_mm: Distance
    base_thicknesses_mm: list[Distance] = Field(min_length=1, max_length=32,
        description="项目允许的底板成品厚度，单值锁定。多值时按几何余量筛选，再取较薄者试画")
    pitch_x_mm: Distance
    pitch_y_mm: Distance
    max_outside_mm: Distance
    side_increment_mm: Distance
    min_wall_mm: Distance
    wall_loss_mm: Allowance = Field(description="孔位、孔径和边界误差的最坏净壁损失，不含槽宽偏差与孔深误差")
    thread: Label
    thread_depth_mm: Distance
    pilot_depth_mm: Distance
    drill_point_angle_deg: float = Field(strict=True, gt=0, lt=180, allow_inf_nan=False)
    screws: ScrewScreen
    clearance_search: ClearanceSearch | None = None


def _job(part, drawing, quantity, *, table=False):
    title = dict(drawing.title_block, Quantity=str(quantity), QuantityLayout="GBAboveDescription")
    updates = dict(title_block=title, sheet="A3", orientation="landscape")
    if table:
        # Separate pilot depth from the outline and the datum from the overall extension.
        updates.update(hole_table=True, name=part.name + "_Holes")
    drawing = drawing.model_copy(update=updates).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"))


def _fixed(name, model, z):
    return dict(id=name, source="part:" + model, place=dict(mode="fixed", offset=[0, 0, z]))


def _layout(m, trial, slot):
    major, pitch, _, _ = ext_thread(m.thread)
    if (m.screws.major_mm, m.screws.pitch_mm) != (major, pitch):
        raise ValueError("screw family differs from tapped support")
    if any(option.root_mm is None for option in m.screws.options):
        raise ValueError("each candidate requires a head fillet diameter bound")
    pilot = tap_drill(m.thread)
    seat, depth = counterbore(m.thread)
    x, y = m.pitch_x_mm/2, m.pitch_y_mm/2
    # Preserve the interface. Widen only the outer walls, never the channel.
    dy, head, wall, loss, channel, initial, tick = map(
        lambda value: Decimal(str(value)),
        (m.pitch_y_mm, seat, m.min_wall_mm, m.wall_loss_mm, slot, trial.side_mm, m.side_increment_mm))
    required = (dy + head - channel)/2 + wall + loss
    side = float((max(required, initial) / tick).to_integral_value(rounding=ROUND_CEILING)*tick)
    outside = slot + 2*side
    slope = math.tan(math.radians(m.drill_point_angle_deg/2))
    if slope <= 0 or not math.isfinite(tip := pilot/2 / slope):
        raise ValueError("invalid drill point depth")
    penetration = m.pilot_depth_mm + m.screws.pilot_depth_error_mm + tip + m.wall_loss_mm
    stocks = [dict(thickness_mm=t, bottom_mm=t-penetration, fits=t-penetration >= m.min_wall_mm-1e-9)
              for t in sorted(set(m.base_thicknesses_mm))]
    stock = next((s for s in stocks if s["fits"]), None)
    grip = trial.floor_mm + trial.depth_mm - depth
    walls = dict(channel=y-(slot+trial.width_deviation_mm+seat)/2, outer=outside/2-y-seat/2,
                 end=trial.length_mm/2-x-seat/2, seats=min(m.pitch_x_mm, m.pitch_y_mm)-seat,
                 base=min(m.base_length_mm/2-x, m.base_width_mm/2-y)-major/2)
    walls = {key: value-m.wall_loss_mm for key, value in walls.items()}
    walls["bottom"] = (stock or stocks[-1])["bottom_mm"]
    issues = [key for key, value in walls.items() if value < m.min_wall_mm-1e-9]
    if outside > min(m.max_outside_mm, m.base_width_mm)+1e-9 or trial.length_mm > m.base_length_mm:
        issues.append("outside")
    if grip <= 0:
        issues.append("counterbore_depth")
    report = dict(issues=issues, stocks=stocks, base_thickness_mm=stock["thickness_mm"] if stock else None,
                  walls_mm=walls, original_side_mm=trial.side_mm, side_mm=side,
                  outside_mm=outside, pilot_tip_mm=tip, grip_mm=grip, production_release=False)
    if issues:
        return report, []
    sites = [MountingSite(tap="Bed", plate="Guide", entry_mm=(a, b, stock["thickness_mm"]),
                          inward=(0, 0, -1), drill_diameter_mm=pilot, drill_depth_mm=m.pilot_depth_mm,
                          clearance_diameter_mm=clearance(m.thread), web_mm=grip,
                          seat_diameter_mm=seat, seat_depth_mm=depth)
             for a, b in product((-x, x), (-y, y))]
    joint = CounterboreJoint(**m.screws.model_dump(), sites=sites, tap_type="blind",
                             thread_depth_mm=m.thread_depth_mm)
    screen = (search_clearance(joint, m.clearance_search) if m.clearance_search
              else plan_counterbore_joint(joint))
    report["screw_screen"] = screen
    if screen["selected"] is None:
        issues.append("selection_review" if screen["status"] == "review_required" else "screw_fit")
        return report, []
    if m.clearance_search:
        sites = [MountingSite.model_validate(row) for row in screen["trial"]["sites"]]
    return report, sites


def mount_guide(report, request):
    """Populate jobs only after separate product, wall and screw checks pass."""
    m, trial = request.mount, request.guide
    guide_job, = report["jobs"]
    slot = guide_job["part"]["parameters"]["SlotW"]
    mount, sites = _layout(m, trial, slot)
    report["mounting"] = mount
    if mount["issues"]:
        report.update(status="unproven", jobs=[])
        if "selection_review" in mount["issues"]:
            report["pending"].append("复核合格组合的安全、总成本、制造及安装依据，当前无法确定唯一试画方案")
        else:
            report["pending"].append("保持工艺槽宽和安装孔距，复核沉孔余壁、外形空间和螺钉极限尺寸")
        return
    gauge = mount["screw_screen"]["trial"]
    gauge_part = PartSpec.model_validate(gauge["part"])
    if len({n.casefold() for n in (trial.part_no, m.base_part_no, m.assembly_part_no, gauge_part.part_no)}) != 4:
        raise ValueError("distinct guide, support, assembly and gauge numbers required")
    pattern = dict(kind="grid", origin=["-PitchX/2", "-PitchY/2"], nx=2, ny=2, dx="PitchX", dy="PitchY")
    params = dict(PitchX=m.pitch_x_mm, PitchY=m.pitch_y_mm)
    guide = guide_job["part"]
    guide["parameters"].update(**params, Side=mount["side_mm"])
    seat = dict(feature="hole", name="Seats", type="counterbore", face="top", size=m.thread, pattern=pattern)
    site = sites[0]
    if site.clearance_diameter_mm != clearance(m.thread):
        seat.update(size=site.clearance_diameter_mm, counterbore=dict(diameter=site.seat_diameter_mm,
                                                                      depth=site.seat_depth_mm))
    guide["features"].append(seat)
    if m.clearance_search:
        report["pending"].append("核实通孔极限尺寸、头下有效支承面、孔位误差与整套选型依据")
    plate = PartSpec.model_validate(guide)
    bed = PartSpec(name="GuideBed", part_no=m.base_part_no, title="导向安装底板", material=m.base_material,
                   parameters=dict(**params, BedL=m.base_length_mm, BedW=m.base_width_mm,
                                   BedH=mount["base_thickness_mm"], TapH=m.thread_depth_mm, DrillH=m.pilot_depth_mm),
                   base=dict(type="extrude", thickness="BedH", profile=dict(shape="rect", width="BedL", height="BedW")),
                   features=[dict(feature="hole", name="Taps", type="tapped", size=m.thread, face="top",
                                  depth="DrillH", thread_depth="TapH", pattern=pattern,
                                  drill_point_angle=m.drill_point_angle_deg)])
    mount["findings"] = {p.name: check_part(resolve_part(p)) for p in (plate, bed, gauge_part)}
    if any(f["severity"] == "error" for rows in mount["findings"].values() for f in rows):
        mount["issues"].append("part_rules")
        report.update(status="unproven", jobs=[])
        report["pending"].append("试装零件规则未通过")
        return
    title = dict(Project=request.project, revision=request.revision, designer="AI")
    plate_sheet = DrawingSpec.model_validate(guide_job["drawing"])
    bed_sheet = DrawingSpec(model=bed.name, title_block=title, notes=["仅供试验，禁止投产。"])
    gauge_sheet = DrawingSpec(model=gauge_part.name, title_block=title, notes=["量规代替螺钉，仅供试装。"])
    assembly = AssemblySpec(name="GuideFit", part_no=m.assembly_part_no, title="导向安装试验",
                            components=[_fixed("Bed", bed.name, 0), _fixed("Guide", plate.name, mount["base_thickness_mm"]),
                                        *gauge["components"]], mounting_sites=sites)
    sheet = DrawingSpec(model=assembly.name, title_block=title, sheet="A2", scale=1,
                        views=[dict(type=t) for t in ("front", "top", "left")] + [dict(type="iso", scale=.75)],
                        balloon_view="top", sections="none",
                        notes=["仅供安装复核，禁止投产。", "四处阶梯量规代替螺钉，不代表实际螺纹配合。"])
    report.update(jobs=[_job(plate, plate_sheet, 1, table=True), _job(bed, bed_sheet, 1, table=True),
                        _job(gauge_part, gauge_sheet, 4)],
                  assembly=assembly.model_dump(mode="json"), assembly_drawing=sheet.model_dump(mode="json"),
                  required_mounting_sites=[site.model_dump(mode="json") for site in sites])
    report["pending"].append("量规不含真实螺纹与头下圆角，另验定位、承载、预紧、防松、工具空间及底板对外安装")


def check_mount_exports(request, report, guide, base, gauge):
    """Compare nominal solids independently and replay every pair at the proposed placements."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .ir.assembly_resolve import matmul, rotate_xyz, translate
    from .learn.step_pair import _common, _mounted
    from .learn.step_sections import _compare_solid

    m = request.mount
    mount = report["mounting"]
    h = mount["base_thickness_mm"]
    bed = BRepPrimAPI_MakeBox(gp_Pnt(-m.base_length_mm/2, -m.base_width_mm/2, 0),
                              m.base_length_mm, m.base_width_mm, h).Solid()
    radius = tap_drill(m.thread)/2
    for x, y in product((-m.pitch_x_mm/2, m.pitch_x_mm/2), (-m.pitch_y_mm/2, m.pitch_y_mm/2)):
        direction = gp_Dir(0, 0, -1)
        axis = gp_Ax2(gp_Pnt(x, y, h+1), direction)
        bore = BRepPrimAPI_MakeCylinder(axis, radius, m.pilot_depth_mm+1).Solid()
        axis = gp_Ax2(gp_Pnt(x, y, h-m.pilot_depth_mm), direction)
        tip = BRepPrimAPI_MakeCone(axis, radius, 0, mount["pilot_tip_mm"]).Solid()
        bed = BRepAlgoAPI_Cut(bed, BRepAlgoAPI_Fuse(bore, tip).Shape()).Shape()
    screws = m.screws
    screen = mount["screw_screen"]
    expected = gauge_solid(screws, screen, mount["grip_mm"], radius)
    comparisons = {"base": _compare_solid(base, bed), "gauge": _compare_solid(gauge, expected)}
    solids = {"part:GuideBed": base, "part:PassGuide": guide, "part:" + screws.prefix + "Gauge": gauge}
    placed = {}
    for component in report["assembly"]["components"]:
        pose = component["place"]
        matrix = matmul(translate(*pose["offset"]), rotate_xyz(*pose["rotate"]))
        placed[component["id"]] = _mounted(solids[component["source"]], matrix[:3])
    pairs = [dict(left=a, right=b, overlap_mm3=_common(placed[a], placed[b]))
             for a, b in combinations(placed, 2)]
    return dict(comparisons=comparisons, pairs=pairs, poses="planned", thread_verified=False,
                matched=all(c["matched"] for c in comparisons.values()) and not any(p["overlap_mm3"] for p in pairs))

"""Size opposing flat fingers for vertical entry around an upright circular workpiece."""
import math
from fractions import Fraction

from pydantic import Field

from .drawing_delivery import Label
from .feed_buffer import _Natural
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .product_family import Allowance
from .rules import check_part, summarize
from .selection_order import Priorities, shortlist


class FingerStock(Strict):
    basis: Label
    width_mm: Distance
    thickness_mm: Distance
    height_mm: Distance
    risk: _Natural
    total_cost_minor: _Natural = Field(description="整对夹指、加工和安装总价，沿用备料方案币种")
    manufacturing: _Natural
    installation: _Natural


class FingerPair(Strict):
    basis: Label = Field(description="两平行指沿 ±Y 闭合，孔沿 Z。输入为两侧共同的最不利界限")
    part_no: Label
    assembly_no: Label
    material: Label
    surface_treatment: Label
    options: dict[Label, FingerStock] = Field(min_length=1, max_length=32)
    pitch_mm: Distance
    bore_mm: Distance
    fastener_radius_mm: Distance = Field(description="包括头部、垫圈与偏心在内的最大安装半径")
    below_mm: Distance = Field(description="底部紧固件最大突出量")
    wall_mm: Distance = Field(description="最小孔口余壁，含孔径与位置偏差补偿")
    above_mm: Distance = Field(description="夹指上端相对名义筒口的高度")
    engagement_mm: Distance = Field(description="最小竖向有效接触长度，含边缘避让")
    face_error_mm: Allowance = Field(description="任一指面在对应方向上相对名义位置的偏差上界，含制造和运动误差")
    open_limit_mm: Distance = Field(description="可设的最大名义总开口")
    side_stroke_mm: Distance = Field(description="每侧可用行程下界")
    reserve_mm: Distance = Field(description="单侧到达接触位置后的行程余量")
    increment_mm: Distance = Field(description="单侧张开位置与竖直进入行程的设定分辨率，闭合以到达接触位置为准")


def _q(value):
    return Fraction(str(value))


def _ceil(value, step):
    return math.ceil(value/step)*step


def _finger(req, stock):
    part = PartSpec(
        name="ParallelPad", title="平行夹指试件", part_no=req.part_no, material=req.material,
        surface_treatment=req.surface_treatment,
        parameters=dict(WidthX=stock.width_mm, DepthY=stock.thickness_mm, Tall=stock.height_mm,
                        Pitch=req.pitch_mm, HoleDia=req.bore_mm),
        base=dict(type="extrude", thickness="Tall", profile=dict(shape="rect", width="WidthX", height="DepthY")),
        features=[dict(feature="hole", name="Mount", face="top", type="simple", size="HoleDia",
                       depth="through", pattern=dict(kind="grid", origin=["-Pitch/2", 0],
                                                     nx=2, ny=1, dx="Pitch", dy=0))])
    return part, summarize(check_part(resolve_part(part)))


def _screen(req, stock, *, radius, min_radius, free_offset, loose_reach, radial_limit,
            nominal_top, top_error, bench_top, ceiling, lift, lift_error, vertical_stroke, gap):
    w, d, h = map(_q, (stock.width_mm, stock.thickness_mm, stock.height_mm))
    e, step, lip = map(_q, (req.face_error_mm, req.increment_mm, req.above_mm))
    pitch, bore, head = map(_q, (req.pitch_mm, req.bore_mm, req.fastener_radius_mm))
    # The loose OD cannot extend past the pocket. A small part may have
    # more travel before the opposite face reaches it than a large part.
    half = _ceil(loose_reach+e+gap, step)
    travel = half-min_radius+free_offset+e+_q(req.reserve_mm)
    head_edge = min((w-pitch)/2, d/2)-e
    wall = min(head_edge-bore/2, pitch-bore)
    r2 = (w/2+e)**2+(half+d+e)**2
    # Fixed approach plane is relative to nominal height, not the actual rim.
    bottom = nominal_top+lip-h-e-_q(req.below_mm)
    approach = max(0, _ceil(nominal_top+top_error+gap-bottom, step))
    engagement = min(h-2*e, h-lip-top_error-e)
    upper = nominal_top+lip+e+max(approach, lift+lift_error)
    issues = [key for key, bad in (
        ("open_limit", 2*half > _q(req.open_limit_mm)),
        ("side_stroke", travel > _q(req.side_stroke_mm)),
        ("closing_limit", travel >= half),
        ("fastener", head < bore/2 or head_edge < head or pitch < 2*head),
        ("wall", wall < _q(req.wall_mm)),
        ("face_span", w/2-e < free_offset+gap),
        ("radial_limit", r2 > radial_limit**2),
        ("engagement", engagement < _q(req.engagement_mm)),
        ("rim_clearance", lip-top_error-e < gap),
        ("bench", bottom-bench_top < gap),
        ("approach_stroke", max(approach, lift+lift_error) > vertical_stroke),
        ("ceiling", ceiling-upper < gap),
    ) if bad]
    return dict(basis=stock.basis, issues=issues, opening_mm=float(2*half),
                entry_gap_mm=float(half-loose_reach-e), side_stroke_mm=float(travel),
                approach_mm=float(approach), engagement_mm=float(engagement), wall_mm=float(wall),
                radial_limit_mm=float(radial_limit), radius_mm=math.sqrt(r2),
                closed_nominal_mm=float(2*radius), overhead_gap_mm=float(ceiling-upper),
                bench_gap_mm=float(bottom-bench_top), total_cost_minor=stock.total_cost_minor)


def _error_budget(req, stock, limits):
    """Find the last feasible whole micron, recalculating discrete setpoints at every probe."""
    def probe(microns):
        candidate = req.model_copy(update={"face_error_mm": microns/1000})
        return _screen(candidate, stock, **limits)

    # Each margin is nonincreasing as the common error allowance increases.
    # The free entry gap rounds up and always satisfies its own lower bound.
    low, high = 0, math.ceil(_q(stock.thickness_mm)*500)
    exact = probe(0)
    if exact["issues"]:
        return dict(max_um=None, limiting=exact["issues"])
    while high-low > 1:
        mid = (low+high)//2
        if probe(mid)["issues"]:
            high = mid
        else:
            low = mid
    boundary = probe(low)
    return dict(max_um=low, limiting=probe(high)["issues"], opening_mm=boundary["opening_mm"],
                approach_mm=boundary["approach_mm"], side_stroke_mm=boundary["side_stroke_mm"])


def plan_fingers(rack, blank, dims, layout, trial):
    req = rack.jaws
    motion = rack.withdrawal
    ids = [rack.part_no, rack.assembly_no, motion.assembly_no, trial["jobs"][1]["part"]["part_no"],
           req.part_no, req.assembly_no]
    if len(set(n.strip().casefold() for n in ids)) != len(ids):
        raise ValueError("use separate finger and opening trial identifiers")
    env = layout["envelope"]
    radius = _q(layout["outside_mm"])/2
    high = _q(env["max_outside_mm"])/2
    thick = _q(blank.thickness_mm)
    top = thick-_q(blank.recess_mm)+_q(layout["height_mm"])
    top_error = (_q(rack.thickness_tol_mm)+_q(rack.depth_tol_mm)
                 +_q(env["max_height_mm"])-_q(layout["height_mm"]))
    limits = dict(radius=radius, min_radius=2*radius-high,
                  free_offset=_q(dims["play"])+_q(rack.position_error_mm),
                  loose_reach=(_q(dims["diameter"])+_q(rack.diameter_tol_mm))/2+_q(rack.position_error_mm),
                  radial_limit=high+_q(rack.grip_overhang_mm), nominal_top=top, top_error=top_error,
                  bench_top=thick+_q(rack.thickness_tol_mm), ceiling=_q(rack.overhead_mm),
                  lift=_q(rack.lift_mm), lift_error=_q(motion.lift_error_mm),
                  vertical_stroke=_q(motion.vertical.available_mm), gap=_q(motion.gap_mm))
    proposals, scores = {}, {}
    for key, stock in req.options.items():
        row = proposals[key] = _screen(req, stock, **limits)
        row["geometry_error_budget"] = _error_budget(req, stock, limits)
        if not row["issues"]:
            _, row["checks"] = _finger(req, stock)
            if not row["checks"]["passed"]:
                row["issues"].append("part_rules")
            else:
                scores[key] = Priorities(stock.risk, stock.total_cost_minor, stock.manufacturing, stock.installation)
    ranking = shortlist(scores, cost_field="total_cost_minor")
    report = dict(status="unresolved", selected=None, basis=req.basis, proposals=proposals, comparison=ranking,
                  production_release=False, purchase_authorized=False,
                  loose_offset_mm=float(limits["free_offset"]),
                  pickup_limit_mm=trial["withdrawal"]["pickup_limit_mm"],
                  separate_centering_required=limits["free_offset"] > _q(motion.pickup_error_mm),
                  unresolved=["两平面不能保证横向定心。起吊前另验定心、夹持力与防坠、接触变形、安装座与紧固件。"
                              "仅核空筒开口与夹指包络，未建驱动和管线。"])
    if ranking["status"] != "preferred_for_review":
        return report
    key, = ranking["preferred"]
    stock = req.options[key]
    pad, _ = _finger(req, stock)
    station = trial["withdrawal"]["pose"]["station"]
    x = _q(dims["pitch"])*Fraction(2*rack.stations.index(station)+1-len(rack.stations), 2)
    y = (_q(proposals[key]["opening_mm"])+_q(stock.thickness_mm))/2
    z = top+_q(req.above_mm)-_q(stock.height_mm)
    centers = [[float(x), float(sign*y), float(z)] for sign in (-1, 1)]
    items = [*trial["assembly"]["components"]]
    for i, center in enumerate(centers, 1):
        items.append(dict(id=f"Finger{i}", source="part:"+pad.name, place=dict(
            mode="offset_csys", to="ASM.CS_Origin", offset=center)))
    asm = AssemblySpec(name="PadEntry", title="空筒夹指张开试装", part_no=req.assembly_no, components=items)
    title = trial["assembly_drawing"]["title_block"]
    views = [dict(type=t) for t in ("front", "top", "left", "iso")]
    sheet = DrawingSpec(model=pad.name, sheet="A3", views=views, sections="none",
                        title_block=dict(title, Quantity="2", QuantityLayout="GBAboveDescription"),
                        notes=["仅试装，禁止投产。", "两件成对使用，孔轴沿升降方向。",
                               "夹持面去毛刺，不得损伤筒壁。"]).for_ai()
    drawing = DrawingSpec(model=asm.name, sheet="A2", sections="none", views=views,
                          title_block=title, balloon_view="top", notes=[
                              "仅核张开位置，禁止起吊。", "安装座、紧固件与驱动未示。",
                              f"名义张开净距 {proposals[key]['opening_mm']:g} mm。",
                              "夹持防坠与定心另验。"]).for_ai()
    return dict(report, status="trial", selected=key, pose=dict(
        station=station, origins_mm=centers, assembly=asm.model_dump(mode="json"),
        assembly_drawing=drawing.planning_payload(),
        job=dict(part=pad.model_dump(mode="json"), drawing=sheet.planning_payload())))


def check_finger(solid, req, choice):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .learn.step_sections import _compare_solid

    stock = req.options[choice]
    x, y, z = stock.width_mm, stock.thickness_mm, stock.height_mm
    part = BRepPrimAPI_MakeBox(gp_Pnt(-x/2, -y/2, 0), x, y, z).Solid()
    for sign in (-1, 1):
        axis = gp_Ax2(gp_Pnt(sign*req.pitch_mm/2, 0, -1), gp_Dir(0, 0, 1))
        tool = BRepPrimAPI_MakeCylinder(axis, req.bore_mm/2, z+2).Solid()
        part = BRepAlgoAPI_Cut(part, tool).Shape()
    return _compare_solid(solid, part)

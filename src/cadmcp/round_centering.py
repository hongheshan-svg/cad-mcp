"""Bound two sequential orthogonal corrections inside a circular nest."""
import math
from fractions import Fraction

from pydantic import Field

from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec
from .ir.common import Strict
from .learn.tripod import Distance
from .product_family import Allowance


class CenteringConditions(Strict):
    basis: Label = Field(description="直立圆件在圆腔内平移，先校一轴并保持，再校另一轴。说明偏差和初始净距的保证条件")
    initial_gap_mm: Allowance = Field(description="定心开始前工件至腔壁的最小径向净距下界，未经预定位时填零")
    running_gap_mm: Distance = Field(description="定心过程中要求保留的径向净距")
    wander_mm: Allowance = Field(description="整个中心轨迹偏离两段理想直线的最大径向误差，含保持和滑移")
    x_bias_mm: Allowance = Field(description="除指面误差外的 X 向对中偏差上界，含工件形状、接触与机构偏差")
    y_bias_mm: Allowance = Field(description="除指面误差外的 Y 向对中偏差上界")


class CenteringTrial(CenteringConditions):
    assembly_no: Label


class RoundCentering(CenteringConditions):
    part_max_od_mm: Distance
    nest_min_id_mm: Distance
    nest_offset_mm: Allowance = Field(description="腔心相对目标中心最大径向位置偏差")
    face_error_mm: Allowance = Field(description="单个指面相对目标的最坏面位误差，两侧误差取均值后仍按此上界计")
    target_mm: Distance = Field(description="完成两步并保持后工件中心允许的最大径向偏差")


def _q(value):
    return Fraction(str(value))


def _upper_root(square):
    scaled = square*10**12
    micro = math.isqrt(math.floor(scaled))
    return Fraction(micro+(micro**2 < scaled), 10**6)


def _required_gap(radius, lateral, available):
    """Smallest guaranteed incoming clearance on a 1 µm grid, if attainable."""
    if available < lateral:
        return None
    low, high = 0, math.floor(radius*1000)
    if (radius-Fraction(high, 1000))**2+lateral**2 > available**2:
        return None
    while low < high:
        mid = (low+high)//2
        if (radius-Fraction(mid, 1000))**2+lateral**2 <= available**2:
            high = mid
        else:
            low = mid+1
    return low/1000


def plan_centering(req: RoundCentering):
    radius = (_q(req.nest_min_id_mm)-_q(req.part_max_od_mm))/2
    initial, travel = _q(req.initial_gap_mm), _q(req.wander_mm)
    if radius <= 0 or initial > radius:
        raise ValueError("initial clearance cannot be guaranteed at the limiting diameters")
    pocket = _q(req.nest_offset_mm)
    error = _q(req.face_error_mm)
    axes = dict(x=error+_q(req.x_bias_mm), y=error+_q(req.y_bias_mm))
    squared = sum(a*a for a in axes.values())
    available = radius-_q(req.running_gap_mm)-travel
    issues = []
    target = _q(req.target_mm)-travel
    if target < 0 or squared > target**2:
        issues.append("residual")
    if available < pocket or squared > (available-pocket)**2:
        issues.append("final_wall")
    if initial < travel+_q(req.running_gap_mm):
        issues.append("initial_wall")
    final_error = _upper_root(squared)
    gap = _q(req.running_gap_mm)
    orders = {}
    for first, lateral_error in axes.items():
        # After the first correction the uncorrected coordinate can still
        # equal the entire starting eccentricity. Its sign is independent
        # of the corrected coordinate and the nest location tolerance.
        side = pocket+lateral_error
        corner = (radius-initial)**2+side**2
        upper = _upper_root(corner)
        # Norm is convex along each leg. Clearance increases with actual
        # radial play at fixed initial gap, so minimum play governs.
        passed = available >= 0 and corner <= available**2
        order = "xy" if first == "x" else "yx"
        # Conservative lower bound on the tolerable drift, including hold.
        budget = dict(start=initial-gap, corner=radius-upper-gap, finish=radius-pocket-final_error-gap,
                      target=_q(req.target_mm)-final_error)
        minimum = min(budget.values())
        orders[order] = dict(corner_ok=passed, corner_gap_mm=float(radius-upper-travel),
                             wander_budget_mm=float(minimum) if minimum >= 0 else None,
                             limiting=[k for k, v in budget.items() if v == minimum],
                             required_initial_mm=_required_gap(radius, side, available),
                             corner_from_nest_mm=[float(side), float(radius-initial)] if first == "x" else
                             [float(radius-initial), float(side)])
    feasible = [key for key, value in orders.items() if value["corner_ok"]]
    if not feasible:
        issues.append("corner_wall")
    if issues:
        feasible = []
    if len(feasible) == 2 and axes["x"] != axes["y"]:
        feasible.sort(key=lambda order: axes[order[0]])
    best = feasible[0] if feasible and (len(feasible) == 1 or axes["x"] != axes["y"]) else None
    return dict(status="trial" if feasible else "unresolved", basis=req.basis, issues=issues, orders=orders,
                feasible_orders=feasible, preferred_order=best, radial_play_min_mm=float(radius),
                final_gap_mm=float(radius-pocket-final_error-travel),
                residual_upper_mm=float(final_error+travel), target_mm=req.target_mm,
                production_release=False, native_executed=False, purchase_authorized=False,
                unresolved=["需核实初始净距、两轴保持和接触滑移。只覆盖直立平移和给定的圆形包络。",
                            "未核驱动、紧固、夹持力、薄壁变形、失压与防坠，禁止据此起吊。"])


def center_trial(rack, dims, layout, trial):
    req, jaws = rack.centering, rack.jaws
    pair = trial["jaws"]
    pad = pair["pose"]["job"]
    if req.assembly_no.strip().casefold() in {v.strip().casefold() for v in (
            rack.part_no, rack.assembly_no, rack.withdrawal.assembly_no, jaws.part_no, jaws.assembly_no,
            trial["jobs"][1]["part"]["part_no"])}:
        raise ValueError("use a distinct centering trial assembly number")
    max_od = layout["envelope"]["max_outside_mm"]
    case = RoundCentering(**req.model_dump(exclude={"assembly_no"}), part_max_od_mm=max_od,
                          nest_min_id_mm=float(_q(dims["diameter"])-_q(rack.diameter_tol_mm)),
                          nest_offset_mm=rack.position_error_mm, face_error_mm=jaws.face_error_mm,
                          target_mm=rack.withdrawal.pickup_error_mm)
    report = plan_centering(case)
    report["inputs"] = case.model_dump(mode="json")
    report["selected"] = pair["selected"]
    stock = jaws.options[pair["selected"]]
    radius = _q(layout["outside_mm"])/2
    smallest = 2*radius-_q(max_od)/2
    # Both pairs may use the same vertical band. Check adjacent inner
    # corners at full inward stroke, allowing the contact reserve on both sides.
    e = _q(jaws.face_error_mm)
    inner = smallest-_q(pair["loose_offset_mm"])-_q(jaws.reserve_mm)-2*e
    inset = inner-_q(stock.width_mm)/2-e
    report["adjacent_projection_mm"] = float(inset)
    if inset <= 0 or 2*inset**2 < _q(rack.withdrawal.gap_mm)**2:
        report["issues"].append("adjacent_fingers")
        report.update(status="unresolved", feasible_orders=[], preferred_order=None)
    if report["issues"]:
        return report

    x, _, z = map(_q, pair["pose"]["origins_mm"][0])
    span = radius+_q(stock.thickness_mm)/2
    centers = [[float(x+sx*span), float(sy*span), float(z)] for sx, sy in ((0, -1), (0, 1), (-1, 0), (1, 0))]
    items = list(trial["assembly"]["components"])
    for i, center in enumerate(centers, 1):
        items.append(dict(id=f"Finger{i}", source="part:"+pad["part"]["name"], place=dict(
            mode="offset_csys", to="ASM.CS_Origin", offset=center, rotate=[0, 0, 90 if i > 2 else 0])))
    assembly = AssemblySpec(name="PadCenter", title="双轴四指定心试装", part_no=req.assembly_no, components=items)
    drawing = DrawingSpec(model=assembly.name, sheet="A2", sections="none", balloon_view="top",
                          views=[dict(type=t) for t in ("front", "top", "left", "iso")],
                          title_block=trial["assembly_drawing"]["title_block"],
                          notes=["四指名义贴合，禁止起吊。", "需预定位并复测入槽净距。",
                                 "先校一轴并保持，再校另一轴。", "安装座、驱动及紧固件未示。",
                                 "接触变形与防坠另验。"]).for_ai()
    revised = dict(pad["drawing"], title_block=dict(pad["drawing"]["title_block"], Quantity="4"))
    report["pose"] = dict(station=pair["pose"]["station"], origins_mm=centers,
                          assembly=assembly.model_dump(mode="json"), assembly_drawing=drawing.planning_payload(),
                          job=dict(part=pad["part"], drawing=revised))
    return report

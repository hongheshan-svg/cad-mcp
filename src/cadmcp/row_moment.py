"""Conservative moment screen on a horizontal X slide. Origin at the adapter bottom hole midpoint."""
from typing import Annotated, Literal
import math

from pydantic import Field

from .drawing_delivery import Label
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .learn.step_pair import placement
from .learn.tripod import Coordinate
from .slot_layout import Allowance

Point = tuple[Coordinate, Coordinate, Coordinate]
Capacity = Annotated[float, Field(strict=True, ge=1e-9, le=1e9, allow_inf_nan=False)]
Ratings = tuple[Capacity, Capacity, Capacity]


class AxisMoments(Strict):
    basis: Label = Field(description="本型号力矩中心、轴向、安装姿态与当前同时载荷下的静动态容许值来源")
    reference_mm: Point = Field(description="滑台力矩中心在接板底面双孔中点坐标系中的位置，X 为行程方向，Z 向上")
    static_nm: Ratings = Field(description="静态允许力矩，依次绕 X、Y、Z，N·m")
    dynamic_nm: Ratings = Field(description="当前工况动态允许力矩，依次绕 X、Y、Z，N·m")
    interaction: Literal["sum_absolute_ratios"]


class MomentStudy(Strict):
    basis: Label = Field(description="水平刚性随动、工艺基准映射、附加件范围、误差、阻力作用线和载荷系数依据")
    product_datum_mm: Point = Field(description="工艺点 (datum_x, datum_y, 0) 在接板底面双孔中点坐标系的位置")
    additional_center_mm: Point = Field(description="附件及独立增补质量的重心包络中心，接板系")
    additional_half_span_mm: tuple[Allowance, Allowance, Allowance]
    resistance_at_mm: Point = Field(description="沿 X 的附加阻力作用点，接板系")
    arm_error_mm: Allowance = Field(description="每轴力臂误差上界，含重心变动、装夹、偏转、轨迹及目录基准误差")
    gravity_m_s2: float = Field(strict=True, ge=9, le=11)
    alternate_datums_mm: list[Point] = Field(default_factory=list, max_length=32,
        description="供复算的整组三维替代取件基准，仅移动产品和共用件，不自动改装或放行")


def _arm(point, ref, error, half=(0, 0, 0)):
    return [abs(x-r)+error+h for x, r, h in zip(point, ref, half, strict=True)]


def _check(first, resistance, drive, rating, moving, *, lifting=False):
    # |r × F| component bounds. No credit for opposing masses or for the sign
    # of acceleration / braking. Distances are mm and forces N.
    x, y, z = first
    g = drive.moments.gravity_m_s2
    # Bound Z inertia using all masses. No X acceleration during lift.
    if lifting:
        g += rating.lift.worst_accel()/1000
    a = rating.acceleration_mm_s2/1000 if moving and not lifting else 0.
    loads = [g*y, g*x+a*z+drive.resistance_n*resistance[2], a*y+drive.resistance_n*resistance[1]]
    moments = [load*drive.force_factor/1000 for load in loads]
    capacity = rating.moments.dynamic_nm if moving else rating.moments.static_nm
    ratios = [m/c for m, c in zip(moments, capacity, strict=True)]
    usage = math.fsum(ratios)
    return dict(bound_nm=moments, ratios=ratios, utilization=usage, margin=1-usage, passed=usage <= 1)


def screen_moments(board, report, plate, rating, direction, check_transfer=None):
    """Bound each mutually exclusive load case. Offsets are translations in process coordinates."""
    drive, row = board.drive, board.product_row
    study, frame = drive.moments, rating.moments
    payload = report["drive"]["payload"]
    tool = report["drive_interfaces"]["tool"]
    thick = drive.adapter.thickness_mm
    targets = [[x, y, thick] for x, y in plate["centers_mm"][:2]]
    pose = placement(dict(axis="x", outward=[0, 0, 1], centers_mm=targets), tool["face"], 1)
    tool_center = apply(pose, tool["centroid_mm"])
    ref, error = frame.reference_mm, study.arm_error_mm
    resistance = _arm(study.resistance_at_mm, ref, error)
    extra = payload["additional_upper_kg"] + max(0., payload["applied_kg"]-payload["computed_kg"])
    fixed = []
    products = {}

    def part(mass, center, half=(0, 0, 0)):
        arms = _arm(center, ref, error, half)
        return dict(upper_kg=mass, center_mm=center, arm_bound_mm=arms,
                    first_moment_bound_kg_mm=[mass*arm for arm in arms])

    fixed.append(part(payload["tool"]["upper_kg"], tool_center))
    fixed.append(part(plate["blank_upper_kg"], [0., 0., thick/2]))
    fixed.append(part(extra, study.additional_center_mm, study.additional_half_span_mm))
    offsets = [(0., 0.), *row.offsets_xy_mm]
    # The coordinate extrema of each translated segment occur at its ends.
    lows, highs = [list(map(f, zip(*offsets))) for f in (min, max)]
    ox, oy = row.datum_xy_mm
    dx, dy, dz = study.product_datum_mm
    shared = []
    for item in report["product_row"]["measured"]:
        x, y, z = item["centroid_mm"]
        x, y = x-ox, y-oy
        low_x, low_y = lows
        high_x, high_y = highs
        if direction == "Y":
            x, y = -y, x
            low_x, high_x, low_y, high_y = -high_y, -low_y, low_x, high_x
        name = item["name"]
        center = [dx+x, dy+y, dz+z]
        half = [(high_x-low_x)/2, (high_y-low_y)/2, 0.]
        mid = [center[0]+(high_x+low_x)/2, center[1]+(high_y+low_y)/2, center[2]]
        term = part(payload["products"][name]["upper_kg"], mid, half)
        term.update(initial_center_mm=center, sweep_half_span_mm=half)
        products[name] = term
        if item["shared"]:
            shared.append(name)

    def evaluate(parts):
        cases = {}
        common = [*fixed, *(parts[k] for k in shared)]
        for name in payload["by_variant_kg"]:
            terms = [*common, parts[name]]
            first = [math.fsum(t["first_moment_bound_kg_mm"][i] for t in terms) for i in range(3)]
            cases[name] = dict(first_moment_bound_kg_mm=first,
                               static=_check(first, resistance, drive, rating, False),
                               dynamic=_check(first, resistance, drive, rating, True))
            if rating.lift:
                cases[name]["lifting"] = _check(first, resistance, drive, rating, True, lifting=True)
        modes = ("static", "dynamic", "lifting") if rating.lift else ("static", "dynamic")
        worst = {mode: max(cases, key=lambda n: cases[n][mode]["utilization"]) for mode in modes}
        issues = [f"axis_{mode}_moment" for mode, n in worst.items() if not cases[n][mode]["passed"]]
        usage = max(cases[n][mode]["utilization"] for mode, n in worst.items())
        return dict(issues=issues, by_variant=cases, governing_variants=worst, peak_utilization=usage)

    result = evaluate(products)
    if study.alternate_datums_mm:
        alternatives = []
        for datum in study.alternate_datums_mm:
            delta = [a-b for a, b in zip(datum, study.product_datum_mm, strict=True)]
            shifted = {name: part(t["upper_kg"], [x+d for x, d in zip(t["center_mm"], delta, strict=True)],
                                  t["sweep_half_span_mm"]) for name, t in products.items()}
            check = evaluate(shifted)
            alt = dict(product_datum_mm=list(datum), issues=check["issues"],
                       governing_variants=check["governing_variants"], peak_utilization=check["peak_utilization"])
            if check_transfer:
                path = check_transfer(datum)
                alt["issues"].extend(path["issues"])
                alt["transfer"] = dict(issues=path["issues"], first_failure=next(iter(path["failures"]), None),
                                       stroke_margin_mm=path["stroke_margin_mm"], grips=path["grips"],
                                       vertical=path["vertical"])
            alternatives.append(alt)
        blocked_pose = check_transfer and check_transfer(study.product_datum_mm)["issues"]
        feasible = [i for i, v in enumerate(alternatives)
                    if not v["issues"] and (blocked_pose or v["peak_utilization"] < result["peak_utilization"])]
        best = min(feasible, key=lambda i: alternatives[i]["peak_utilization"], default=None)
        result["adjustment"] = dict(alternatives=alternatives, best_for_review=best, applied=False,
                                    requires_replan=True)
    return dict(**result, products=products, tool=fixed[0], adapter=fixed[1], additional=fixed[2],
                resistance_arm_mm=resistance, rating=frame.model_dump(mode="json"), production_release=False)

"""Worst-case fit of a headed insert. All tolerances are explicit one-sided magnitudes."""
from decimal import Decimal, ROUND_CEILING

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length


class FitBudget(Strict):
    basis: Label
    opening_diameter_pm_mm: Allowance = Field(description="中心沉孔和通孔直径的 ± 偏差，不是半径")
    insert_diameter_pm_mm: Allowance = Field(description="接头大端、杆和承压面外径的 ± 偏差")
    seat_depth_pm_mm: Allowance
    head_thickness_pm_mm: Allowance
    closure_pm_mm: Allowance = Field(description="封板贴合面相对沉孔口的附加轴向误差")
    plate_thickness_pm_mm: Allowance = Field(description="法兰本体厚度的 ± 偏差")
    chamfer_pm_mm: Allowance
    eccentricity_mm: Allowance = Field(description="头部和杆部各自需覆盖的合计径向偏心上限")
    axial_reserve_mm: Length
    radial_reserve_mm: Length
    max_axial_play_mm: Length
    max_radial_play_mm: Length
    minimum_stop_land_mm: Length
    minimum_bore_length_mm: Length
    diameter_step_mm: Length
    depth_step_mm: Length


def _d(value):
    return Decimal(str(value))


def _increase(current, minimum, increment):
    if current >= minimum:
        return current
    return (minimum/increment).to_integral_value(rounding=ROUND_CEILING)*increment


def _targets(joint):
    b = joint.fit
    dz = _d(b.seat_depth_pm_mm)+_d(b.head_thickness_pm_mm)+_d(b.closure_pm_mm)
    dr = (_d(b.insert_diameter_pm_mm)+_d(b.opening_diameter_pm_mm))/2+_d(b.eccentricity_mm)
    return dz, dr, _d(joint.axial_demand_mm)+_d(b.axial_reserve_mm), _d(joint.radial_demand_mm)+_d(b.radial_reserve_mm)


def required_openings(joint, measured, existing=None):
    """Derive the three cuts from mating geometry alone, optionally preserving larger cuts."""
    b = joint.fit
    dz, dr, z_target, r_target = _targets(joint)
    step = _d(b.diameter_step_mm)
    cuts = {}
    for key, feature in (("Socket", "head_diameter_mm"), ("Bore", "stem_diameter_mm")):
        lower = _d(measured[feature])+2*(r_target+dr)
        cuts[key] = _increase(_d(existing[key]) if existing else Decimal(0), lower, step)
    lower = _d(round(measured["head_thickness_mm"], 8))+z_target+dz
    cuts["SocketDepth"] = _increase(_d(existing["SocketDepth"]) if existing else Decimal(0), lower,
                                    _d(b.depth_step_mm))
    return cuts


def size_openings(joint, params, measured, radial_loss):
    """Smallest grid-aligned enlargement. Never reduce existing cuts or relax limits."""
    b = joint.fit
    # The STEP shoulder is a fitted plane. Remove sub-nanometre registration noise.
    head = _d(measured["head_diameter_mm"])
    stem = _d(measured["stem_diameter_mm"])
    stop = _d(measured["stop_diameter_mm"])
    thickness = _d(round(measured["head_thickness_mm"], 8))
    recess, bore, depth = (_d(params[k]) for k in ("Socket", "Bore", "SocketDepth"))
    height, c = _d(params["Height"]), _d(params["EdgeC"])
    di, do = _d(b.insert_diameter_pm_mm), _d(b.opening_diameter_pm_mm)
    dz, dr, z_target, r_target = _targets(joint)
    if (min(head, stem, stop) <= di or thickness <= _d(b.head_thickness_pm_mm)
            or c <= _d(b.chamfer_pm_mm) or min(recess, bore) <= do or depth <= _d(b.seat_depth_pm_mm)):
        raise ValueError("tolerance consumes a nominal dimension")

    def screen(socket, hole, reach):
        axial = reach-thickness
        head_gap, stem_gap = (socket-head)/2, (hole-stem)/2
        max_radius = head_gap+dr
        bevel = c+_d(b.chamfer_pm_mm)
        straight = height-_d(b.plate_thickness_pm_mm)-reach-_d(b.seat_depth_pm_mm)-2*bevel
        # Guaranteed concentric band shared by both faces even at the loose end.
        shift = max(Decimal(0), max_radius)
        land = min((stop-di)/2-shift, (socket-do)/2)-max((hole+do)/2+bevel, (stem+di)/2+shift)
        limits = {
            "short_axial_travel": axial-dz-z_target,
            "head_clearance": head_gap-dr-r_target,
            "stem_clearance": stem_gap-dr-r_target,
            "excess_axial_play": _d(b.max_axial_play_mm)-axial-dz,
            "excess_head_play": _d(b.max_radial_play_mm)-max_radius,
            "retaining_land": land-_d(b.minimum_stop_land_mm),
            "bore_length": straight-_d(b.minimum_bore_length_mm),
            "rim_budget": _d(radial_loss)-do/2-_d(b.chamfer_pm_mm),
        }
        return dict(dimensions_mm=dict(Socket=float(socket), Bore=float(hole), SocketDepth=float(reach)),
                    axial_range_mm=[float(axial-dz), float(axial+dz)],
                    head_radial_range_mm=[float(head_gap-dr), float(max_radius)],
                    stem_radial_min_mm=float(stem_gap-dr), stop_land_min_mm=float(land),
                    bore_length_min_mm=float(straight), margins_mm={k: float(v) for k, v in limits.items()},
                    issues=[k for k, v in limits.items() if v < 0])

    cuts = required_openings(joint, measured, params)
    after = screen(cuts["Socket"], cuts["Bore"], cuts["SocketDepth"])
    before = screen(recess, bore, depth)
    return dict(budget=b.model_dump(mode="json"), insert=measured, before=before, after=after,
                changed=before["dimensions_mm"] != after["dimensions_mm"],
                production_release=False, motion_authorized=False)

"""Sizing and comparison of one-piece stepped gripping fingers, independent of CAD."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Length
from .rules import hole_edge_screen_mm


Nonnegative = Annotated[float, Field(strict=True, ge=0, le=10000, allow_inf_nan=False)]


class PinTransport(Strict):
    """Bound the vertical body load on a horizontal pin held between flat contacts."""
    basis: Label
    pin_density_kg_m3: float = Field(strict=True, gt=0, le=1e5, allow_inf_nan=False)
    pin_mass_factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False)
    vertical_m_s2: Length
    contact_span_min_mm: Length
    center_error_mm: Nonnegative
    contact_mismatch_mm: Nonnegative
    support_setback_mm: Nonnegative
    mount_motion_mm: Nonnegative


class FingerStock(Strict):
    root_mm: Length
    pair_cost: float | None = Field(default=None, strict=True, gt=0, le=1e9, allow_inf_nan=False)


class FingerSearch(Strict):
    basis: Label
    tool: Label
    number: Label
    material: Label
    material_density_kg_m3: float | None = Field(default=None, strict=True, gt=0, le=1e5, allow_inf_nan=False)
    stocks: list[FingerStock] = Field(min_length=1, max_length=6)
    cost_basis: Label | None = None
    transitions_mm: list[Length] = Field(min_length=1, max_length=16)
    mount_mm: Length
    bore_mm: Length
    pitch_mm: Length
    size_tolerance_mm: Length
    station_tolerance_mm: Length
    hole_wall_loss_mm: Length
    transport: PinTransport | None = None
    normal_per_jaw_n: tuple[Length, Length]
    shoulder_factor: float = Field(strict=True, ge=1., le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def ranges(self):
        if self.normal_per_jaw_n[0] > self.normal_per_jaw_n[1]:
            raise ValueError("reversed clamp force limits")
        if len(set(self.transitions_mm)) != len(self.transitions_mm) or (
                len({s.root_mm for s in self.stocks}) != len(self.stocks)):
            raise ValueError("repeated finger stock or transition")
        if any((s.pair_cost is None) != (self.cost_basis is None) for s in self.stocks):
            raise ValueError("use comparable complete pair costs or leave all costs open")
        return self


def dimensions(search, tool, stock, transition):
    return dict(reach_mm=tool.reach_mm, nose_mm=tool.pad_radius_mm, width_mm=tool.jaw_width_mm,
                tip_mm=tool.jaw_thickness_mm, root_mm=stock.root_mm, transition_mm=transition,
                mount_mm=search.mount_mm, bore_mm=search.bore_mm, pitch_mm=search.pitch_mm)


def limits(search, tool):
    t = search.size_tolerance_mm
    a = search.station_tolerance_mm
    if (min(tool.jaw_thickness_mm, tool.jaw_width_mm) <= t
            or min(s.root_mm for s in search.stocks) <= tool.jaw_thickness_mm+2*t
            or min(search.transitions_mm) <= a or max(search.transitions_mm)+a >= tool.reach_mm
            or search.bore_mm >= min(tool.jaw_width_mm-t, search.pitch_mm, search.mount_mm-search.pitch_mm)):
        raise ValueError("incompatible gripping section, transition, or mounting pad")
    wall = (min(tool.jaw_width_mm-t, search.mount_mm-search.pitch_mm, search.pitch_mm)
            - search.bore_mm)/2-search.hole_wall_loss_mm
    return dict(min_wall_mm=wall, required_mm=hole_edge_screen_mm(search.bore_mm))


def pin_loading(search, tool, volume_mm3, center_x_mm, ends, diameter_mm):
    """Use the worst overhang of either end, irrespective of the cheaper approach."""
    carry = search.transport
    if not carry:
        raise ValueError("transport assumptions missing")
    if not search.material_density_kg_m3 or carry.contact_span_min_mm > diameter_mm:
        raise ValueError("check finger density and pin contact span")
    if 2*carry.center_error_mm+carry.contact_mismatch_mm >= tool.jaw_width_mm-search.size_tolerance_mm:
        raise ValueError("resultant outside the usable grip")
    edge = (search.mount_mm-search.pitch_mm-search.bore_mm)/2-search.hole_wall_loss_mm
    if carry.support_setback_mm >= edge:
        raise ValueError("support runs into a mounting bore; solid-section model invalid")
    inset = tool.tail_setback_mm+tool.jaw_width_mm/2
    offsets = [abs(ends[0]+inset-center_x_mm), abs(ends[1]-inset-center_x_mm)]
    arm = max(offsets)+carry.center_error_mm+search.size_tolerance_mm/2
    mass = volume_mm3*1e-9*carry.pin_density_kg_m3*carry.pin_mass_factor
    weight = mass*carry.vertical_m_s2
    return dict(basis=carry.basis, pin_volume_mm3=volume_mm3, center_x_mm=center_x_mm,
                offsets_mm=offsets, offset_bound_mm=arm, pin_mass_bound_kg=mass, body_force_n=weight,
                moment_nmm=arm*weight, contact_span_mm=carry.contact_span_min_mm,
                mismatch_mm=carry.contact_mismatch_mm, support_mm=tool.reach_mm+carry.support_setback_mm,
                mount_motion_mm=carry.mount_motion_mm, transport_verified=False)


def bending(search, tool, case, root, transition, loading=None):
    """Worst of both axial directions. Mean preload P gives opposing normals P ± W/2."""
    if bool(loading) != bool(search.transport):
        raise ValueError("pin transport requires registered mass and overhang")
    low, high = search.normal_per_jaw_n
    load = loading or {}
    half = load.get("body_force_n", 0.)/2
    span = load.get("contact_span_mm", 1.)
    bias = load.get("moment_nmm", 0.)/span
    ratio = load.get("mismatch_mm", 0.)/span
    # Tangential reactions are A/2 ± M/d. Unequal contact locations can add
    # P*delta to the moment even when the two normal forces nearly cancel.
    friction = case.friction_min
    slope = friction-ratio
    threshold = (case.axial_demand_n/2+bias+friction*half)/slope if slope > 0 else None
    slip = 2*(friction*(low-half)-bias-low*ratio)
    width = tool.jaw_width_mm-search.size_tolerance_mm
    thin = tool.jaw_thickness_mm-search.size_tolerance_mm
    thick = root-search.size_tolerance_mm
    length = load.get("support_mm", tool.reach_mm)
    nose = tool.pad_radius_mm
    split = transition+search.station_tolerance_mm
    if not 0 < split < length or not 0 < thin <= thick or width <= 0:
        raise ValueError("invalid stepped finger section")
    # Bound the finger's distributed load by uninterrupted maximum root
    # stock from the very nose. Use minimum section inertia throughout.
    q = 0.
    if search.transport:
        q = ((tool.jaw_width_mm+search.size_tolerance_mm)*(root+search.size_tolerance_mm)
             * search.material_density_kg_m3*1e-9*search.transport.vertical_m_s2)
    contact_z = contact_x = tip_z = tip_x = dead_z = dead_contact = 0.
    for a, b, h in ((0., split, thin), (split, length, thick)):
        iz = 12/(case.modulus_mpa*width*h**3)
        ix = 12/(case.modulus_mpa*h*width**3)
        contact = (b**3-a**3)/3
        tip = contact+nose*(b**2-a**2)/2
        contact_z += iz*contact
        contact_x += ix*contact
        tip_z += iz*tip
        tip_x += ix*tip
        # Virtual work of q*(x+nose)^2/2 at contact and at the free end.
        dead_z += iz*q*((b+nose)**4-(a+nose)**4)/8
        dead_contact += iz*q*(contact*(2*nose)+(b**4-a**4)/4+nose**2*(b**2-a**2)/2)/2
    dead_z += 12*q*nose**4/(8*case.modulus_mpa*width*thin**3)
    budget = min(tool.margin_mm, case.deflection_limit_mm)-load.get("mount_motion_mm", 0.)

    def response(preload):
        axial = case.axial_demand_n/2+bias+preload*ratio
        normal = preload+half

        def stress(x, h):
            return 6/(width*h)*((normal*x+q*(x+nose)**2/2)/h+axial*x/width)

        dz = tip_z*normal+dead_z
        dx = tip_x*axial
        return math.hypot(dx, dz), search.shoulder_factor*stress(split, thin), stress(length, thick)

    tip, knee, base = response(high)
    axial = case.axial_demand_n/2+bias+high*ratio
    failures = []
    if low <= half:
        failures.append("contact_lost")
    if threshold is None or low <= threshold:
        failures.append("insufficient_friction")
    if max(base, knee) >= case.bending_limit_mpa:
        failures.append("bending_limit")
    if tip >= budget:
        failures.append("deflection_limit")
    # Deflection and both stresses increase monotonically with preload.
    left, right = 0., max(0., budget)/tip_z
    for _ in range(56):
        mid = (left+right)/2
        travel, shoulder, support = response(mid)
        if travel < budget and max(shoulder, support) < case.bending_limit_mpa:
            left = mid
        else:
            right = mid
    if threshold is None or threshold >= left:
        failures.append("empty_preload_window")
    return dict(tip_mm=tip, dx_mm=tip_x*axial, dz_mm=tip_z*(high+half)+dead_z,
                contact_mm=math.hypot(contact_x*axial, contact_z*(high+half)+dead_contact),
                tip_reserve_mm=budget-tip, tip_dead_load_mm=dead_z, normal_min_n=low-half,
                normal_max_n=high+half, axial_per_contact_bound_n=axial,
                preload_above_n=threshold, preload_below_n=left,
                friction_bound_n=max(0., slip), friction_reserve_n=slip-case.axial_demand_n,
                shoulder_mpa=knee, root_mpa=base, bending_reserve_mpa=case.bending_limit_mpa-max(base, knee),
                issues=failures, strength_verified=False)


def compare(search, tool, case, corridors, loading=None):
    """Filter geometry and load failures before comparing costs and machining volumes."""
    wall = limits(search, tool)
    rows = []
    for stock in search.stocks:
        for transition in search.transitions_mm:
            result = bending(search, tool, case, stock.root_mm, transition, loading)
            issues = list(result["issues"])
            if wall["min_wall_mm"] < wall["required_mm"]:
                issues.append("mount_wall")
            routes = [i for i, r in enumerate(corridors) if r["root_mm"] == stock.root_mm
                      and transition > r["transition_above_mm"]+1e-5]
            if not routes:
                issues.append("no_clear_corridor")
            blank = stock.root_mm*tool.jaw_width_mm*(tool.reach_mm+tool.pad_radius_mm+search.mount_mm)
            cut = ((stock.root_mm-tool.jaw_thickness_mm)*tool.jaw_width_mm*(transition+tool.pad_radius_mm)
                   + math.pi/2*search.bore_mm**2*stock.root_mm)
            rows.append(dict(root_mm=stock.root_mm, transition_mm=transition, pair_cost=stock.pair_cost,
                             per_blank_mm3=blank, removal_mm3=cut, loads=result, routes=routes, issues=issues))

    def order(i):
        item = rows[i]
        return (item["pair_cost"] if search.cost_basis else item["per_blank_mm3"],
                item["removal_mm3"], -len(item["routes"]), item["loads"]["tip_mm"], item["root_mm"])

    passed = sorted((i for i, r in enumerate(rows) if not r["issues"]), key=order)
    return dict(basis=search.basis, loading=loading, wall=wall, rows=rows, eligible=passed, cost_basis=search.cost_basis,
                comparison="pair_cost" if search.cost_basis else "stock_volume_only",
                corridors=corridors, strength_verified=False, purchase_authorized=False,
                production_release=False, installation_verified=False)

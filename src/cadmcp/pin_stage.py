"""Compare nested Y/Z steering stages using the reviewed pin and gripper loads."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .finger_search import Nonnegative
from .floating_head import FloatingHead, evaluate as head_fit
from .grip_drive import Rank
from .ir.common import Strict
from .jaw_pickup import Length
from .opposed_springs import SpringPair, evaluate as springs
from .ring_plate import RingFile
from .selection_order import Priorities, shortlist


class Duty(Strict):
    basis: Label
    gravity_m_s2: Length
    acceleration_m_s2: Length
    dwell_s: Length
    load_factor: float = Field(strict=True, gt=1., le=100., allow_inf_nan=False)
    inner: Literal["y", "z"]


class StageAxis(Strict):
    basis: Label
    carriage_kg: Length
    fixed_kg: Length
    drag_n: Nonnegative
    cable_n: Nonnegative
    thrust_minus_n: Length
    thrust_plus_n: Length
    static_hold_n: Length | None = None
    rated_mass_kg: Length
    rated_speed_mm_s: Length
    settle_s: Nonnegative
    loaded_residual_mm: Nonnegative
    tracking_mm: Nonnegative
    pair: SpringPair | None = None


class Coupling(Strict):
    head: FloatingHead
    mounting_error_mm: Nonnegative


class SteeringStage(Strict):
    basis: Label
    evidence: Literal["assumed", "documented"]
    y: StageAxis
    z: StageAxis
    gripper_kg: Length
    moving_extras_kg: Nonnegative
    patch_spacing_mm: Length
    min_load_share: float = Field(strict=True, gt=0., le=.5, allow_inf_nan=False)
    coupling: Coupling | None = None
    power_loss_basis: Label | None = None
    risk: Rank | None = None
    drive_cost_minor: Rank | None = None
    guide_cost_minor: Rank | None = None
    integration_cost_minor: Rank | None = None
    manufacturing: Rank | None = None
    installation: Rank | None = None


class StageVariant(Strict):
    basis: Label
    pin_number: Label
    finger_number: Label
    tip_offset_mm: Length
    travel_mm: Length
    options: dict[Label, SteeringStage] = Field(min_length=1, max_length=8)


class StageStudy(Strict):
    reference: RingFile
    duty: Duty
    currency: Label
    cost_basis: Label
    variants: dict[Label, StageVariant] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def unique(self):
        parts = [n.casefold() for v in self.variants.values() for n in (v.pin_number, v.finger_number)]
        labels = [n for v in self.variants.values() for n in v.options]
        if len(set(parts)) != len(parts) or len(set(n.casefold() for n in labels)) != len(labels):
            raise ValueError("expected separate part numbers and distinct stage options")
        if any(len(n) > 48 for n in [*labels, *self.variants]):
            raise ValueError("stage identifier too long")
        return self


def derive(base, duty, variant):
    """Only vary the initial tip bound, controlled travel and trial numbers."""
    from .clevis_design import ClevisDesign

    if not (base.pin_lead and base.pin_lead.stop and base.pin_entry.centering.mode == "controlled"):
        raise ValueError("a controlled pin dwell study is required")
    raw = base.model_dump(mode="json")
    raw["pin_lead"].update(number=variant.pin_number, entry_offset_mm=variant.tip_offset_mm, basis=variant.basis)
    raw["finger_search"]["number"] = variant.finger_number
    raw["pin_entry"]["centering"]["range_mm"] = variant.travel_mm
    transport = raw["finger_search"]["transport"]
    transport["vertical_m_s2"] = max(transport["vertical_m_s2"], duty.gravity_m_s2+duty.acceleration_m_s2)
    transport["basis"] = duty.basis
    return ClevisDesign.model_validate(raw)


def move_time(distance_mm, speed_mm_s, acceleration_m_s2):
    """Ideal rest-to-rest trapezoid, without jerk limitation."""
    a = 1000*acceleration_m_s2
    if distance_mm <= speed_mm_s**2/a:
        return 2*math.sqrt(distance_mm/a)
    return distance_mm/speed_mm_s+speed_mm_s/a


def _axis(duty, axis, name, mass, limits):
    forces = {}
    issues = []
    missing = []
    pair = None
    if axis.pair:
        pair = springs(axis.pair, *(limits[name+"_"+k]["required_mm"] for k in ("minus", "plus")))
        if not pair["passed"]:
            issues.append("spring_range")
    if mass > axis.rated_mass_kg:
        issues.append("payload")
    hold = 0.
    for sense in ("minus", "plus"):
        spring = pair["resistance_n"][sense] if pair else 0.
        gravity = mass*duty.gravity_m_s2 if name == "z" and sense == "plus" else 0.
        # Upward thrust also brakes downward motion. Never subtract helpful
        # friction or credit the spring as a fail-safe retaining device.
        static = gravity+spring+axis.cable_n
        hold = max(hold, static*duty.load_factor)
        need = duty.load_factor*(static+axis.drag_n+mass*duty.acceleration_m_s2)
        margin = getattr(axis, "thrust_"+sense+"_n")-need
        if margin <= 1e-8:
            issues.append(sense+"_thrust")
        forces[sense] = dict(required_n=need, reserve_n=margin, spring_n=spring, gravity_n=gravity)
    if axis.static_hold_n is None:
        missing.append("power_loss_hold")
    elif axis.static_hold_n <= hold+1e-8:
        issues.append("power_loss_hold")
    return dict(moving_kg=mass, forces=forces, holding_required_n=hold, springs=pair,
                issues=issues, missing=missing)


def evaluate(option, duty, spec, report):
    """One load combination for simultaneous axes. No certification of the inputs."""
    t = report["transition"]
    index, drive, route = t["selected"]
    case, = [r for r in t["results"] if r["row"] == index and r["drive"] == drive]
    if not t["screened"] or case["issues"] or not any(
            r["index"] == route and not r["issues"] for r in case["routes"]):
        raise ValueError("unqualified dwell")
    req = report["drive"]["rows"][str(index)]["requirements"]
    load = report["loading"]
    contact = report["rows"][index]["loads"]
    search = spec.finger_search
    stop = spec.pin_lead.stop
    tool, = [tool for tool in spec.tools if tool.name == search.tool]
    payload = load["pin_mass_bound_kg"]+2*req["mass_per_finger_kg"]+option.gripper_kg+option.moving_extras_kg
    inner = getattr(option, duty.inner)
    axes = {}
    issues = []
    missing = []
    for name in ("y", "z"):
        axis = getattr(option, name)
        mass = payload+axis.carriage_kg
        if name != duty.inner:
            mass += inner.carriage_kg+inner.fixed_kg
        result = _axis(duty, axis, name, mass, case["limits"])
        if not axis.pair and any(getattr(stop, name+"_"+s).spring_travel_mm is not None for s in ("minus", "plus")):
            result["missing"].append("spring_pair")
        issues.extend(name+"_"+issue for issue in result["issues"])
        missing.extend(name+"_"+issue for issue in result["missing"])
        axes[name] = result
    if option.power_loss_basis is None:
        missing.append("power_loss_basis")
    tracking = math.hypot(option.y.tracking_mm, option.z.tracking_mm)
    residual = math.hypot(option.y.loaded_residual_mm, option.z.loaded_residual_mm)
    if tracking > stop.tracking_error_mm+1e-12:
        issues.append("tracking")
    if residual > spec.pin_entry.centering.residual_mm+1e-12:
        issues.append("loaded_residual")
    distance = case["travel_required_mm"]
    coupling = None
    if option.coupling:
        coupling = head_fit(option.coupling.head, travel_mm=distance+option.coupling.mounting_error_mm)
        if not coupling["passed"] or coupling["radial_limit_mm"] <= coupling["travel_mm"]+1e-8:
            issues.append("coupling_clearance")
    transit = move_time(distance, min(option.y.rated_speed_mm_s, option.z.rated_speed_mm_s), duty.acceleration_m_s2)
    total = transit+max(option.y.settle_s, option.z.settle_s)
    if total > duty.dwell_s:
        issues.append("dwell_time")
    # Two contact bands per jaw, centred on the registered grip.
    # Opposite tangential forces counter the yaw moment from the overhang.
    spacing = option.patch_spacing_mm
    if spacing+2*search.transport.center_error_mm+load["mismatch_mm"] >= tool.jaw_width_mm-search.size_tolerance_mm:
        issues.append("patch_outside_grip")
    force_y = duty.load_factor*load["pin_mass_bound_kg"]*duty.acceleration_m_s2
    side = force_y*(.5+load["offset_bound_mm"]/spacing)/2
    # Distribute the pre-existing axial traction in proportion to patch
    # normal load. Bound the worst tangential resultant at the weaker band.
    traction = math.hypot(contact["axial_per_contact_bound_n"], side/option.min_load_share)
    reserve = spec.grip_case.friction_min*contact["normal_min_n"]-traction
    if reserve <= 1e-8:
        issues.append("combined_slip")
    costs = (option.drive_cost_minor, option.guide_cost_minor, option.integration_cost_minor)
    cost = sum(costs) if None not in costs else None
    return dict(axes=axes, coupling=coupling, base_payload_kg=payload, travel_mm=distance, transit_s=transit,
                required_s=total, time_reserve_s=duty.dwell_s-total, residual_mm=residual, tracking_mm=tracking,
                side_per_patch_n=side, friction_reserve_n=reserve, issues=issues, missing=missing,
                screened=not issues and not missing, evidence=option.evidence, total_cost_minor=cost,
                purchase_authorized=False, production_release=False)


def rank(study, rows):
    scores = {}
    for variant in study.variants.values():
        for key, option in variant.options.items():
            row = rows[key]
            if row["screened"]:
                scores[key] = Priorities(option.risk, row["total_cost_minor"], option.manufacturing, option.installation)
    ranking = shortlist(scores, cost_field="total_cost_minor")
    assumed = [key for key in scores if rows[key]["evidence"] != "documented"]
    if assumed:
        ranking.update(hypothetical_order=ranking["preferred"], preferred=[], assumed=assumed, status="assumptions_only")
    return ranking

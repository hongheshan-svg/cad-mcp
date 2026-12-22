"""Preliminary planar bending of a perforated rectangular return arm, N and mm."""
from __future__ import annotations

import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Distance
from .slot_layout import Allowance, Length
from .standards import clearance


class ArmStudy(Strict):
    basis: Label = Field(description="材料状态、模量下界、载荷与公差依据，说明刚接假设和允许挠度的来源")
    modulus_mpa: Length
    allowable_normal_mpa: Distance = Field(description="已考虑设计余量的名义正应力限值，仅筛弯曲加轴力")
    max_tip_mm: Distance = Field(description="悬臂端竖向挠度预算，另核接头、扭转及承托变形")
    joint_stiffness_nm_rad: float | None = Field(None, strict=True, ge=1e-6, le=1e12, allow_inf_nan=False,
        description="可选，根部绕 X 的等效转动刚度下界，N·m/rad，必须来自独立计算或实测。缺省仅反算要求")
    width_loss_mm: Allowance
    thickness_loss_mm: Allowance
    bore_growth_mm: Allowance
    length_growth_mm: Allowance
    alternatives_mm: list[tuple[Distance, Distance]] = Field(default_factory=list, max_length=12,
        description="可选毛坯宽度和厚度，mm。原截面优先，原截面不合格时按提交顺序尝试")

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.alternatives_mm)) != len(self.alternatives_mm):
            raise ValueError("duplicate arm alternatives")
        return self


def beam_response(width, depth, length, modulus, point, distributed, couple, axial):
    """Cantilever superposition. All load arguments are non-negative magnitudes."""
    inertia = width*depth**3/12
    moment = point*length + distributed*length**2/2 + couple
    rigidity = modulus*inertia
    terms = dict(end_force=point*length**3/(3*rigidity),
                 self_weight=distributed*length**4/(8*rigidity),
                 end_moment=couple*length**2/(2*rigidity))
    slope = (point*length**2/2 + distributed*length**3/6 + couple*length)/rigidity
    return dict(inertia_mm4=inertia, root_moment_nmm=moment, axial_n=axial, point_n=point,
                distributed_n_mm=distributed, couple_nmm=couple, tip_terms_mm=terms,
                tip_mm=math.fsum(terms.values()), slope_rad=slope,
                normal_mpa=moment*depth/(2*inertia) + axial/(width*depth))


def _with_joint(case, length, budget, stiffness):
    # Small-angle response of a rotational spring in series with the beam.
    # With no stiffness evidence report the rigid-root result and the
    # stiffness that would consume the entire remaining displacement budget.
    moment_nm = case["root_moment_nmm"]/1000
    reserve = budget-case["tip_mm"]
    minimum = length*moment_nm/reserve if reserve > 0 else None
    angle = moment_nm/stiffness if stiffness is not None else None
    total = case["tip_mm"]+(length*angle if angle is not None else 0.)
    case.update(min_joint_stiffness_nm_rad=minimum, joint_angle_rad=angle, total_tip_mm=total)


def screen_arm(spec, h, passage, cycle, gravity):
    study, load = spec.flexure, spec.moments
    width, nominal_length, thick = h["arm_size_mm"]
    length = nominal_length+study.length_growth_mm
    post_hole = clearance(spec.post_thread)+study.bore_growth_mm
    seat_hole = passage+study.bore_growth_mm
    # The two post holes are transverse. The two central bores are in
    # separate cross sections. Reject patterns for which this ceases to hold.
    usable = width-study.width_loss_mm
    extra = 0.
    if "tray_mount" in h:
        from .standards import ext_thread

        extra = 2*(ext_thread(h["tray_mount"]["thread"])[0]+study.bore_growth_mm)
    net = usable-max(2*post_hole, seat_hole, extra)
    depth = thick-study.thickness_loss_mm
    issues = []
    report = dict(issues=issues, net_width_mm=net, min_thickness_mm=depth, span_mm=length,
                  modulus_mpa=study.modulus_mpa, root_verified=False, torsion_verified=False,
                  strength_verified=False, production_release=False, cases=[])
    row_pitch = h.get("post_row_pitch_mm", 0.)
    if (min(net, depth) <= 0 or spec.post_pitch_mm <= post_hole
            or (row_pitch and (row_pitch <= post_hole or row_pitch+post_hole >= spec.post_thickness_mm))
            or spec.post_pitch_mm+post_hole >= usable or h["tray_pitch_mm"] <= seat_hole
            or h["reach_mm"]-(row_pitch+h["tray_pitch_mm"])/2 <= (seat_hole+post_hole)/2
            or spec.edge_margin_mm*2 <= seat_hole):
        issues.append("arm_net_section")
        return report

    # Use full blank length, minimum net width throughout and uncut stock for
    # gravity. Superpose worst vertical and axial loads, ignoring cancellation.
    vertical = load.factor*(gravity+load.lift_acceleration_mm_s2/1000)
    horizontal = load.factor*max(cycle.acceleration_mm_s2, cycle.stop_acceleration_mm_s2)/1000
    sign = h["sign"]
    root_y = h["arm_y_mm"]+sign*nominal_length/2-h["slide_offset_y_mm"]
    mid_z = h["tray_bottom_z_mm"]-h["slide_z_mm"]-thick/2
    for station in h["moments"]["stations"]:
        by_name = {p["name"]: p for p in station["parts"]}
        extra = (by_name["work"], by_name["tray"], by_name["attachments"])
        carried = math.fsum(p["upper_kg"] for p in extra)
        arm_mass = by_name["arm"]["upper_kg"]
        drag = load.drag_n*load.factor
        couple = drag*(abs(load.drag_at_mm[2]-mid_z)+load.error_mm)
        for part in extra:
            points = [part["center_mm"]] if part["center_mm"] is not None else part["bounds_mm"]
            dy = max(abs(root_y-p[1]) for p in points)+load.error_mm
            dz = max(abs(mid_z-p[2]) for p in points)+load.error_mm
            # A load centre beyond the tip adds an end couple. A closer
            # load is still charged at the tip, including unplaced hardware.
            couple += part["upper_kg"]*(vertical*max(0., dy-length)+horizontal*dz)
        couple += arm_mass*horizontal*(thick/2+load.error_mm)
        case = beam_response(net, depth, length, study.modulus_mpa, carried*vertical,
                             arm_mass*vertical/length, couple, (arm_mass+carried)*horizontal+drag)
        _with_joint(case, length, study.max_tip_mm, study.joint_stiffness_nm_rad)
        case.update(station=station["station"], product=station["product"])
        report["cases"].append(case)
    beam_only = max(c["tip_mm"] for c in report["cases"])
    deflection = max(c["total_tip_mm"] for c in report["cases"])
    required = [c["min_joint_stiffness_nm_rad"] for c in report["cases"]]
    report.update(beam_tip_mm=beam_only, joint_included=study.joint_stiffness_nm_rad is not None,
                  min_joint_stiffness_nm_rad=None if None in required else max(required))
    stress = max(c["normal_mpa"] for c in report["cases"])
    gap = min(s["lower_bound_mm"] for s in h["sweep"])-deflection
    report.update(max_tip_mm=deflection, max_normal_mpa=stress, nominal_gap_less_tip_mm=gap,
                  tip_margin_mm=study.max_tip_mm-deflection, stress_margin_mpa=study.allowable_normal_mpa-stress)
    if deflection > study.max_tip_mm:
        issues.append("arm_deflection" if beam_only > study.max_tip_mm else "arm_joint_rotation")
    if stress > study.allowable_normal_mpa:
        issues.append("arm_normal_stress")
    if gap <= spec.gap_mm+1e-7:
        issues.append("arm_gap_reserve")
    return report


def _integrate_tip(case, report, width, bores, divisions):
    """Virtual unit tip force. Integrate separately at each projected rim boundary."""
    length = report["span_mm"]
    points = {0., length}
    for center, radius in bores:
        points.update(v for v in (center-radius, center+radius) if 0 < v < length)
    knots = sorted(points)
    scale = 12/(report["modulus_mpa"]*report["min_thickness_mm"]**3)
    terms = []
    for low, high in zip(knots, knots[1:]):
        dx = (high-low)/divisions
        for i in range(divisions):
            x = low+(i+.5)*dx
            net = width-math.fsum(2*math.sqrt(max(0., r*r-(x-center)**2)) for center, r in bores)
            if net <= 0:
                raise ValueError("empty measured arm section")
            d = length-x
            moment = case["point_n"]*d+case["distributed_n_mm"]*d*d/2+case["couple_nmm"]
            terms.append(moment*d*scale*dx/net)
    return math.fsum(terms)


def audit_sections(data, body, study, layout):
    """Only after native pose and whole-solid comparison. Never relax the design screen."""
    from .learn.step_pair import _bounds
    from .learn.step_scene import _local_geometry

    low, high = _bounds(body)
    width, length, depth = [b-a for a, b in zip(low, high, strict=True)]
    rims, _ = _local_geometry(data)
    ends = [[], []]
    for (x, y, z), axis, radius in rims:
        face = 0 if abs(z-low[2]) < 1e-5 else 1
        if abs(abs(axis[2])-1) > 1e-7 or (face and abs(z-high[2]) >= 1e-5):
            raise ValueError("arm audit requires planar through-hole rims")
        station = high[1]-y if layout["sign"] > 0 else y-low[1]
        ends[face].append((round(x, 6), round(station, 6), round(radius, 6)))
    count = 6 if layout.get("post_row_pitch_mm") else 4
    if layout.get("tray_mount"):
        count += 2
    if len(set(ends[0])) != count or len(rims) != 2*count or sorted(ends[0]) != sorted(ends[1]):
        raise ValueError("expected "+{4: "four", 6: "six", 8: "eight"}[count]+" matching through holes for arm review")
    bores = [(s, r+study.bore_growth_mm/2) for _, s, r in ends[0]]
    report = layout["flexure"]
    if (abs(length+study.length_growth_mm-report["span_mm"]) > 1e-5
            or abs(depth-study.thickness_loss_mm-report["min_thickness_mm"]) > 1e-5):
        raise ValueError("arm cross-section and beam length disagree")
    cases = []
    for c in report["cases"]:
        rigid = _integrate_tip(c, report, report["net_width_mm"], [], 4096)
        coarse, fine = (_integrate_tip(c, report, width-study.width_loss_mm, bores, n)
                        for n in (512, 2048))
        tolerance = max(1e-7, c["tip_mm"]*1e-5)
        if (not all(math.isfinite(x) for x in (rigid, coarse, fine))
                or abs(rigid-c["tip_mm"]) > tolerance or abs(fine-coarse) > tolerance
                or fine > rigid+tolerance):
            raise ValueError("cannot reproduce beam response from measured arm sections")
        cases.append(dict(station=c["station"], uniform_mm=rigid, varying_mm=fine,
                          refinement_delta_mm=abs(coarse-fine)))
    return dict(bores_x_from_root_radius_mm=sorted(ends[0]), cases=cases, rigid_root=True,
                replaces_screen=False, production_release=False)

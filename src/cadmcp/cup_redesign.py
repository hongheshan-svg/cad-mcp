"""Compare circular cup footprints without promoting theoretical suction to a rating."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .opposed_ports import PortEnd, port_stack
from .pickup_vacuum import CupVacuum, pressure_screen
from .slot_layout import Allowance, Length
from .standards import tapped_size


class ReplacementCup(Strict):
    front: PortEnd
    through_pilot: bool = Field(False, description="前后同规格螺纹共用贯穿底孔，不使用后侧台阶深度")
    nominal_lip_mm: Length
    max_lip_mm: Length
    height_mm: Length = Field(description="吸盘安装面至工作唇面的轴向距离，含压缩假设，不含螺纹")
    theoretical_normal_N: Length
    reference_vacuum_kpa: float = Field(strict=True, gt=0, le=101.325, allow_inf_nan=False)
    reference_surface: Label
    vacuum: CupVacuum

    @model_validator(mode="after")
    def check(self):
        if not (self.vacuum.effective_diameter_mm or 0) <= self.max_lip_mm or self.nominal_lip_mm > self.max_lip_mm:
            raise ValueError("invalid replacement lip diameter")
        if self.vacuum.capacity:
            raise ValueError("replacement trials require separate joint capacity review")
        return self


class CupRedesign(Strict):
    basis: Label
    options: dict[Label, ReplacementCup] = Field(min_length=1, max_length=6)
    rear: PortEnd
    rear_pilot_depth_mm: Length
    boss_diameter_mm: Length
    min_wall_mm: Length
    radial_error_mm: Allowance
    thickness_loss_mm: Allowance
    min_end_gap_mm: Length
    density_kg_m3: Length
    export_step: bool = False

    @model_validator(mode="after")
    def check(self):
        rear = tapped_size(self.rear.male_thread)
        for option in self.options.values():
            front = tapped_size(option.front.male_thread)
            if option.through_pilot:
                if front != rear:
                    raise ValueError("through pilot requires matching front and rear threads")
            elif front[1] >= rear[1]:
                raise ValueError("stepped seat requires a larger rear pilot")
        return self


def boss_section(outer, bore, radial_error):
    """Nominal concentric annulus with the larger thread diameter, for sensitivity only."""
    if outer <= bore:
        return None
    inertia = math.pi*(outer**4-bore**4)/64
    modulus = 2*inertia/outer
    return dict(outer_mm=outer, assumed_bore_mm=bore, remaining_wall_mm=(outer-bore)/2-radial_error,
                inertia_mm4=inertia, section_modulus_mm3=modulus,
                nominal_bending_mpa_per_nmm=1/modulus, strength_verified=False)


def pitch_screen(q, option, trials, duty, depths, thickness):
    spec = q.redesign
    height = math.fsum(depths)/len(depths)-option.height_mm
    reach = thickness+height
    ports = port_stack(option.front, spec.rear, reach, spec.min_end_gap_mm, spec.thickness_loss_mm)
    front = ports["ends"]["front"]["projection_max_mm"]
    rear = ports["ends"]["rear"]["projection_max_mm"]
    depth = spec.rear_pilot_depth_mm
    reserve = None if option.through_pilot else reach-spec.thickness_loss_mm-depth-front
    issues = list(ports["issues"])
    if height <= 1e-5:
        issues.append("nonpositive_boss")
    if reserve is not None and (reserve <= 0 or depth <= rear):
        issues.append("insufficient_pilot_depth")
    diameter = tapped_size(spec.rear.male_thread)[0]
    section = boss_section(spec.boss_diameter_mm, diameter, spec.radial_error_mm)
    if section is None or section["remaining_wall_mm"] < spec.min_wall_mm:
        issues.append("boss_wall")
    if q.vacuum.position_error_mm < spec.radial_error_mm or q.radial_reserve_mm < q.vacuum.position_error_mm:
        issues.append("position_allowance")
    radius = option.max_lip_mm/2
    checks = []
    tool = max(option.front.tool_radius_mm, spec.rear.tool_radius_mm, radius)+spec.radial_error_mm
    for trial, row in zip(trials, duty["trials"], strict=True):
        pitch = trial["pitch_mm"]
        cases = row["cases"]
        failed = list(issues)
        edge = min(c["edge_distance_mm"] for c in trial["source"]+trial["destination"])
        land = edge-radius-q.radial_reserve_mm
        if land <= 1e-6:
            failed.append("footprint")
        if pitch <= max(spec.boss_diameter_mm, 2*tool, 2*(radius+q.radial_reserve_mm)) or (
                pitch-diameter-2*spec.radial_error_mm < q.min_web_mm):
            failed.append("pair_clearance")
        if any(c["issues"] for c in cases.values()):
            failed.append("load_or_contact_limit")
        arm = min(((pitch-c["exclusive_min_pitch_mm"])/2 for c in cases.values()
                   if "exclusive_min_pitch_mm" in c), default=None)
        if arm is None or arm <= 1e-6:
            failed.append("insufficient_moment_arm")
        screen = pressure_screen(option.vacuum, cases, radius)
        if "running_pressure_shortfall" in screen["issues"]:
            failed.append("running_pressure_shortfall")
        peaks = [p["normal_N"] for p in screen.get("peaks", [])]
        if peaks and any(force >= option.theoretical_normal_N and pressure <= option.reference_vacuum_kpa
                         for force, pressure in zip(peaks, option.vacuum.minimum_kpa, strict=True)):
            failed.append("exceeds_catalog_reference")
        checks.append(dict(pitch_mm=pitch, footprint_margin_mm=land, moment_arm_margin_mm=arm,
                           issues=failed, min_margin_mm=None if failed else min(land, arm),
                           pressure=screen))
    candidates = [i for i, t in enumerate(checks) if not t["issues"]]
    best = max(candidates, key=lambda i: (checks[i]["min_margin_mm"], -abs(trials[i]["each_shift_mm"])),
               default=None)
    return dict(boss_height_mm=height, thickness_mm=reach, front_pilot_reserve_mm=reserve,
                through_pilot=option.through_pilot,
                ports=ports, nominal_boss_section=section, checks=checks, local_trial_index=best, seat_trial=None,
                remaining=["joint_capacity", "seal_and_compression", "full_assembly", "loss_protection",
                           "boss_strength", "cost_manufacture_installation"], purchase_authorized=False, production_release=False)

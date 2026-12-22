"""Quasi-static direct-acting guided clamp with a rectangular overhanging arm."""
import math
from decimal import ROUND_CEILING, ROUND_FLOOR
from itertools import combinations

from pydantic import Field, model_validator

from .arm_mount import ArmMount, mount_window, screen_mount
from .drawing_delivery import Label
from .drill_unload import unload_envelope, unload_window
from .ir import PartSpec
from .ir.common import Strict
from .materials import MATERIALS
from .pneumatic_screen import single_rod_areas
from .slot_layout import Allowance, Length, _d


class GuidedCylinder(Strict):
    reference: Label
    bore_mm: Length
    rod_mm: Length
    command_mpa: tuple[Length, Length] = Field(description="允许的调压设定范围，已扣除供压与调压器限制")
    increment_mpa: Length = Field(ge=1e-6)
    pressure_error_mpa: Allowance
    back_mpa: tuple[Allowance, Allowance] = Field(description="压紧时有杆腔背压范围")
    friction_abs_n: Allowance = Field(description="两方向总阻力上界，静止时取正负两向")
    moving_weight_n: tuple[Length, Length] = Field(description="含压臂、压头、导向滑台等全部随动重量范围")
    return_min_mpa: Length
    return_back_max_mpa: Allowance
    return_reserve_n: Length
    usable_stroke_mm: Length
    guide_moment_limit_nmm: Length
    extra_moment_abs_nmm: Allowance = Field(description="随动偏重、接头偏心等对导向中心的附加力矩上界")

    @model_validator(mode="after")
    def validate_drive(self):
        single_rod_areas(self.bore_mm, self.rod_mm)
        if (self.command_mpa[0] <= self.pressure_error_mpa or
                any(lo > hi for lo, hi in (self.command_mpa, self.back_mpa, self.moving_weight_n))):
            raise ValueError("invalid guided cylinder operating range")
        return self


class GuidedArm(Strict):
    mount: ArmMount | None = None
    basis: Label = Field(max_length=1024)
    cylinder: GuidedCylinder
    material: Label
    width_mm: Length
    thickness_mm: Length
    root_gap_mm: Length = Field(description="工件负 Y 边至滑台前缘的距离")
    mount_length_mm: Length = Field(description="臂后部有效夹持长度，导向中心在夹持区中心")
    hole_pitch_mm: Length
    hole_diameter_mm: Length
    nose_mm: Length = Field(description="压点至臂前端沿正 Y 的距离")
    tip_height_mm: Length
    loss_mm: Allowance = Field(description="尺寸、定位及接口误差合计对每项余量的最大损失，另计压点误差")
    min_web_mm: Length
    elastic_modulus_mpa: Length
    bending_allow_mpa: Length
    shear_allow_mpa: Length
    deflection_allow_mm: Length
    lift_required_mm: Length = Field(description="含装卸净距、工件厚度变化和行程损失，不含压臂弯曲")

    @model_validator(mode="after")
    def geometry(self):
        if self.material not in MATERIALS or self.loss_mm >= min(self.width_mm, self.thickness_mm):
            raise ValueError("expected known arm material and positive net section")
        return self


def _geometry(model, setup):
    arm = setup.arm
    clamps = setup.contacts.clamps
    y, = {c.center_mm[1] for c in clamps.values()}
    root = model.bbox.ymin-arm.root_gap_mm
    rear = root-arm.mount_length_mm
    nose = y+arm.nose_mm
    return root, rear, nose


def _section(arm, length, load):
    width = arm.width_mm-arm.loss_mm
    thick = arm.thickness_mm-arm.loss_mm
    inertia = width*thick**3/12
    # Invert only the rectangular section checks at this fixed load. A new
    # thickness changes the mass and envelope and requires a new full trial.
    minima = dict(bending=math.sqrt(6*load*length/(width*arm.bending_allow_mpa)),
                  shear=1.5*load/(width*arm.shear_allow_mpa),
                  bending_deflection=(4*load*length**3/(arm.elastic_modulus_mpa*width*arm.deflection_allow_mm))**(1/3))
    governing = max(minima, key=minima.__getitem__)
    return dict(span_mm=length, force_bound_n=load, inertia_mm4=inertia,
                min_nominal_thickness_mm=minima[governing]+arm.loss_mm, governing=governing,
                bending_mpa=load*length*thick/(2*inertia), shear_mpa=1.5*load/(width*thick),
                bending_deflection_mm=load*length**3/(3*arm.elastic_modulus_mpa*inertia))


def _pressure(drive, target, error):
    areas = single_rod_areas(drive.bore_mm, drive.rod_mm)
    push, pull = areas["push_area_mm2"], areas["pull_area_mm2"]
    loss = drive.friction_abs_n + drive.pressure_error_mpa*push
    low = drive.moving_weight_n[0]-pull*drive.back_mpa[1]-loss
    high = drive.moving_weight_n[1]-pull*drive.back_mpa[0]+loss
    p0 = max(drive.command_mpa[0], (target-error-low)/push)
    p1 = min(drive.command_mpa[1], (target+error-high)/push)
    step = _d(drive.increment_mpa)
    first = (_d(p0)/step).to_integral_value(rounding=ROUND_CEILING)
    last = (_d(p1)/step).to_integral_value(rounding=ROUND_FLOOR)
    if last < first:
        return None
    p = float((first+(last-first)//2)*step)
    forces = [push*p+low, push*p+high]
    if forces[0] < target-error or forces[1] > target+error:
        return None
    return dict(command_n=target, pressure_grid_mpa=[float(first*step), float(last*step)],
                trial_mpa=p, force_n=forces)


def select_arm(model, request, setup, first, last, step):
    """Filter force commands before cost ranking. Do not edit the supplied layout."""
    arm = setup.arm
    drive = arm.cylinder
    clamps = setup.contacts.clamps
    if len({c.center_mm[1] for c in clamps.values()}) != 1:
        raise ValueError("guided clamps require a common Y row")
    root, rear, nose = _geometry(model, setup)
    loss = arm.loss_mm
    half = arm.width_mm/2
    thickness = arm.thickness_mm
    max_error = max(c.error_mm for c in clamps.values())
    disk = max(c.diameter_mm/2+c.error_mm for c in clamps.values())
    web = min((arm.mount_length_mm-arm.hole_pitch_mm-arm.hole_diameter_mm)/2,
              half-arm.hole_diameter_mm/2, arm.hole_pitch_mm-arm.hole_diameter_mm)-loss
    overhang = nose-root-arm.nose_mm
    tip_margin = min(half, arm.nose_mm, overhang)-disk-loss
    volume = (arm.width_mm*(nose-rear)-math.pi*arm.hole_diameter_mm**2/2)*thickness
    mass = volume*MATERIALS[arm.material]["density"]/1e9
    result = dict(basis=arm.basis, reference=drive.reference, production_release=False, purchase_authorized=False,
                  length_mm=nose-rear, root_y_mm=root, tip_margin_mm=tip_margin, web_mm=web)
    if tip_margin <= 0 or web < arm.min_web_mm or arm.root_gap_mm <= loss or arm.tip_height_mm <= loss:
        return dict(result, status="arm_geometry_conflict")
    if arm.mount:
        mount = result["mount"] = screen_mount(arm, nose-rear)
        if mount["issues"]:
            return dict(result, status="mount_geometry_conflict")
    envelopes = {}
    for key, tip in clamps.items():
        bound = setup.bounds[key]
        drive_key = "Drive_"+key
        body = setup.bounds.get(drive_key)
        x, _ = tip.center_mm
        if (bound.low_mm[0] > x-half-loss or bound.high_mm[0] < x+half+loss
                or bound.low_mm[1] > rear-loss or bound.high_mm[1] < nose+loss
                or bound.top_mm < arm.tip_height_mm+thickness+loss):
            raise ValueError("include the full closed arm in the fixture envelope: "+key)
        if (body is None or drive_key in clamps or drive_key in setup.contacts.pads
                or body.low_mm[0] > x-half-loss or body.high_mm[0] < x+half+loss
                or body.low_mm[1] > rear-loss or body.high_mm[1] < root+loss
                or body.top_mm < arm.tip_height_mm+thickness+loss):
            raise ValueError("include the slide and rear mount in "+drive_key)
        if body.high_mm[1] >= model.bbox.ymin:
            return dict(result, status="drive_stock_conflict")
        if arm.mount and body.top_mm < arm.tip_height_mm+thickness+loss+arm.mount.head_height_max_mm:
            raise ValueError("include the screw heads in "+drive_key)
        envelopes[key] = (bound, body)
    if any(abs(a.center_mm[0]-b.center_mm[0]) <= arm.width_mm+2*loss
           for a, b in combinations(clamps.values(), 2)):
        return dict(result, status="arm_overlap")
    for a, b in combinations(envelopes.values(), 2):
        if any(all(u.high_mm[i] >= v.low_mm[i] and v.high_mm[i] >= u.low_mm[i] for i in range(2))
               for u in a for v in b):
            return dict(result, status="drive_envelope_conflict")
    result.update(arm_mass_kg=mass)
    if drive.moving_weight_n[1] < mass*9.80665:
        return dict(result, status="moving_weight_conflict")
    if setup.unload:
        envelope = result["unload"] = unload_envelope(model, request, setup)
        if envelope["issues"]:
            return dict(result, status="unload_conflict")
    areas = single_rod_areas(drive.bore_mm, drive.rod_mm)
    lift = (drive.return_min_mpa*areas["pull_area_mm2"]-drive.return_back_max_mpa*areas["push_area_mm2"]
            -drive.friction_abs_n-drive.moving_weight_n[1])
    result.update(return_available_n=lift, **areas)
    if lift < drive.return_reserve_n:
        return dict(result, status="return_force_conflict")
    if last-first > step*8191:
        raise ValueError("narrow the force range to at most 8192 settings")
    error = request.loads.clamp_error_n
    feasible = []
    failure = None
    for i in range(int((last-first)//step)+1):
        pressure = _pressure(drive, float(first+step*i), error)
        if pressure is None:
            continue
        # Bound the whole admitted force band, not just the midpoint. Treat
        # even the payload weight as a tip load at the outermost free end.
        peak = pressure["command_n"]+error
        section = _section(arm, nose-root+loss, peak+drive.moving_weight_n[1])
        moment = peak*(overhang+arm.mount_length_mm/2+loss+max_error)+drive.extra_moment_abs_nmm
        stroke = arm.lift_required_mm+section["bending_deflection_mm"]
        trial = dict(**pressure, section=section, guide_moment_nmm=moment, required_stroke_mm=stroke)
        issues = [key for key, demand, limit in (
            ("guide_moment", moment, drive.guide_moment_limit_nmm),
            ("bending", section["bending_mpa"], arm.bending_allow_mpa),
            ("shear", section["shear_mpa"], arm.shear_allow_mpa),
            ("bending_deflection", section["bending_deflection_mm"], arm.deflection_allow_mm),
            ("stroke", stroke, drive.usable_stroke_mm)) if demand > limit]
        if arm.mount:
            window = trial["mount_window"] = mount_window(arm.mount, mount, peak, moment)
            if not window["feasible"]:
                issues.append("mount_preload")
        if setup.unload:
            transfer = trial["unload_window"] = unload_window(
                setup.unload, envelope, request.min_gap_mm, drive.usable_stroke_mm, section["bending_deflection_mm"])
            trial["required_stroke_mm"] = max(stroke, transfer["required_stroke_mm"])
            if transfer["lift_grid_mm"] is None:
                issues.append("unload_opening")
        if issues:
            failure = dict(result, status="arm_limit_conflict", issues=issues, trial=trial)
            break  # All upper demands, including opening of the joint, are nondecreasing.
        feasible.append(trial)
    if not feasible:
        return failure or dict(result, status="pressure_conflict")
    chosen = feasible[(len(feasible)-1)//2]
    return dict(result, status="arm_screen_passed", trial=chosen,
                first_limit=dict(trial=failure["trial"], issues=failure["issues"]) if failure else None,
                feasible_commands_n=[t["command_n"] for t in feasible])


def arm_trial(model, setup, number):
    arm = setup.arm
    root, rear, nose = _geometry(model, setup)
    length = nose-rear
    center = (nose+rear)/2
    offset = root-arm.mount_length_mm/2-center
    part = PartSpec(name="FixtureArm", part_no=number+"-Arm", title="导向压臂试件", material=arm.material,
                    surface_treatment="无",
                    base=dict(type="extrude", thickness=arm.thickness_mm,
                              profile=dict(shape="rect", width=arm.width_mm, height=length)),
                    features=[dict(feature="hole", name="Mount", type="simple", face="top",
                                   size=arm.hole_diameter_mm,
                                   positions=[[0, offset+d*arm.hole_pitch_mm/2] for d in (-1, 1)])])
    positions = [[tip.center_mm[0], center, model.bbox.zmax+arm.tip_height_mm]
                 for tip in setup.contacts.clamps.values()]
    return part, positions

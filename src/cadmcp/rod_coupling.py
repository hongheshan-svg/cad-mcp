"""Installed coaxial coupling. Straight walls are limits on a trial, not evidence of thread form."""
import math
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .guided_axis import HandoffVariant, plan_guided_handoff
from .ir.common import Strict
from .rod_engagement import EngagementCase, _evaluate, _shared_window
from .slot_layout import Allowance, Length, Position
from .standards import ext_thread


Metric = Annotated[str, Field(pattern=r"^M[1-9]\d?(?:\.\d+)?[x×X]\d+(?:\.\d+)?$", max_length=32)]


class CouplingCase(Strict):
    basis: Label
    projection_error_mm: Allowance
    minimum_joint_mm: Length
    minimum_nut_mm: Length
    tip_loss_mm: Allowance
    root_loss_mm: Allowance = Field(description="从输入的外牙名义长度末端扣除的损失")
    joint_entry_loss_mm: Allowance
    joint_exit_loss_mm: Allowance
    nut_front_loss_mm: Allowance
    nut_back_loss_mm: Allowance
    end_reserve_mm: Allowance


class RodSeat(Strict):
    basis: Label
    cylinder_path: Label
    joint_path: Label
    tip_sample_mm: Length = Field(description="从杆尖往后采样，须覆盖锁母和扁位")
    external_length_mm: Length = Field(description="杆端名义外牙长度或明确注明的试算值")
    rod_thread: Metric
    joint_thread: Metric | None = None
    nut_thread: Metric | None = None
    cases: dict[Label, CouplingCase] = Field(default_factory=dict, max_length=24)
    try_midpoint: bool = Field(default=False, description="仅试算共同伸入范围中点。保持锁母贴合面和接料位不动")

    @model_validator(mode="after")
    def check(self):
        if self.cylinder_path == self.joint_path or self.external_length_mm > self.tip_sample_mm:
            raise ValueError("require distinct components and a sample covering the external length")
        for size in (self.rod_thread, self.joint_thread, self.nut_thread):
            if size:
                d, pitch, *_ = ext_thread(size)
                if not 0 < pitch < d/2:
                    raise ValueError("invalid thread pitch")
        return self


class RodStudy(RodSeat):
    guide: HandoffVariant
    shift_mm: Position
    cylinder: RouteExport
    joint: RouteExport
    body_roles: list[Literal["rod", "frame"]] | None = Field(
        default=None, description="如已有运动方案，按快照顺序核对活塞杆、锁母和固定实体")


class RodCoupling(RodStudy):
    structure: Label
    structure_sha256: Digest
    configuration: Label
    assembly_sha256: Digest


def _interval(lo, hi):
    return [lo, hi] if lo <= hi else None


def _windows(q, g, extensions):
    return coupling_windows(q.cases, q.guide.budget, q.guide.drive.stroke_mm, g, extensions)


def interface_windows(cases, g):
    """Limit rod insertion by both receivers before evaluating actuator travel."""
    rows = {}
    for name, c in cases.items():
        case = EngagementCase(
            basis=c.basis, projection_error_mm=c.projection_error_mm, minimum_plate_mm=c.minimum_joint_mm,
            minimum_nut_mm=c.minimum_nut_mm, tip_loss_mm=c.tip_loss_mm, root_loss_mm=c.root_loss_mm,
            plate_entry_loss_mm=max(g["joint_wall_mm"][0], c.joint_entry_loss_mm),
            plate_bottom_loss_mm=max(g["tap_mm"]-g["joint_wall_mm"][1], c.joint_exit_loss_mm),
            nut_front_loss_mm=c.nut_front_loss_mm, nut_back_loss_mm=c.nut_back_loss_mm)
        row = _evaluate(case, dict(g, minimum_reserve_mm=c.end_reserve_mm))
        sides = row["interfaces"]
        sides["joint"] = sides.pop("plate")
        row["issues"] = [s.replace("plate_", "joint_") for s in row["issues"]]
        rows[name] = row
    return rows, _shared_window(rows)


def coupling_windows(cases, b, stroke, g, extensions):
    """Keep the captured mating face fixed. A deeper insertion consumes extension at both ends."""
    p = g["projection_mm"]
    rows, _ = interface_windows(cases, g)
    for name, row in rows.items():
        error = cases[name].projection_error_mm + b.drive_error_mm
        cylinder = _interval(p + b.retract_reserve_mm + error - extensions[0],
                             p + stroke - b.extend_reserve_mm - error - extensions[1])
        both = row.pop("projection_window_mm")
        common = (_interval(max(cylinder[0], both[0]), min(cylinder[1], both[1])) if cylinder and both else None)
        if not cylinder or not cylinder[0] <= p <= cylinder[1]:
            row["issues"].append("drive_reserve")
        if not common and both:
            row["issues"].append("no_common_projection")
        row.update(current_meets_case=not row["issues"], projection_window_mm=common,
                   interface_window_mm=both, cylinder_window_mm=cylinder)
    return rows, _shared_window(rows) if rows else None


def _bind(q, scene, load):
    from .cylinder_tools import RetractedCylinder, _end
    from .ir.assembly_resolve import invert_rigid, matmul, translate
    from .learn.body_motion import _match
    from .learn.layout_neighbors import PairChecks
    from .learn.step_pair import _bounds, _mounted

    checks = PairChecks([q.cylinder, q.joint], load)
    for path, ref in ((q.cylinder_path, q.cylinder), (q.joint_path, q.joint)):
        if path not in scene[0] or scene[0][path][:2] != (ref.native_sha256, ref.configuration):
            raise ValueError("coupling reference differs from installed part or configuration")
    drive = q.guide.drive
    key = scene[0][q.cylinder_path]
    ref = RetractedCylinder(source=q.cylinder, body_count=key[2], stroke_mm=drive.stroke_mm,
                            projection_mm=drive.projection_mm)
    raw = checks.placed(scene, q.cylinder_path)
    order = _match(raw, scene[3][q.cylinder_path])
    info, _, nut, local = _end(ref, checks.solids[key[:2]], q.tip_sample_mm)
    group = info["cylinder"]
    roles = ["rod" if i in (group["rod"], group["nut"]) else "frame" for i in order]
    if q.body_roles is not None and q.body_roles != roles:
        raise ValueError("motion groups disagree with the measured rod and locknut")
    axis = "XYZ".index(drive.axis)
    sign = 1 if drive.extends_toward == "+" else -1
    frame = matmul(info["frame_mm"], invert_rigid(scene[1][q.cylinder_path]))
    if (math.dist(frame[0][:3], [sign if i == axis else 0 for i in range(3)]) > 1e-9
            or abs(frame[0][3]+sign*drive.retracted_tip_mm) > 1e-5):
        raise ValueError("guide axis or retracted rod tip differs from assembly")
    joint, = checks.placed(scene, q.joint_path)
    joint = _mounted(joint, frame[:3])
    seat = _bounds(joint)[0][0]
    if abs(seat-sign*(drive.mating_face_mm-drive.retracted_tip_mm)) > 1e-5:
        raise ValueError("coupling seat differs from the guide mating face")
    # Normalized X starts on the joint entrance. The locknut bears on X=0.
    p = drive.projection_mm
    binding = dict(snapshot_to_step_ids=[i+1 for i in order], roles=roles,
                   rod_body_index=order.index(group["rod"]), nut_body_index=order.index(group["nut"]),
                   assembly_from_seat_mm=matmul(invert_rigid(frame), translate(round(seat, 6), 0., 0.)))
    return (binding, info["diameter_mm"], _mounted(local["Rod"], translate(p, 0., 0.)[:3]),
            _mounted(nut, translate(p, 0., 0.)[:3]), _mounted(joint, translate(-round(seat, 6), 0., 0.)[:3]))


def _geometry(q, diameter, rod, nut, joint):
    return coupling_geometry(q, q.guide.drive.projection_mm, diameter, rod, nut, joint)


def coupling_geometry(q, p, diameter, rod, nut, joint):
    from .installed_tools import _faces
    from .installed_trial import explain_seat
    from .jaw_contact import _patch
    from .learn.step_access import _cylinder
    from .learn.step_pair import _bounds, _common
    from .rod_engagement import _full_diameter_limit
    from .rod_probe import _nose_profile
    from .traverse_trial import EPS, _walls

    walls = []
    for body in (joint, nut):
        a, b = [round(pt[0], 6) for pt in _bounds(body)]
        full = [w for w in _walls(body, 0) if math.hypot(*w[:2]) < EPS]
        if len(full) != 1:
            raise ValueError("require one straight coaxial bore per receiver")
        _, _, bore, start, end = full[0]
        if not (2*EPS < bore < diameter and a-EPS <= start < end <= b+EPS):
            raise ValueError("invalid pilot or straight wall span")
        core = _cylinder((0., 0., 0.), (1., 0., 0.), bore/2-EPS, a, b)
        if _common(core, body) > EPS:
            raise ValueError("coupling study requires unobstructed through bores")
        walls.append((a, b, bore, start, end))
    (front, back, pilot, j0, j1), (rear, face, bore, n0, n1) = walls
    if max(abs(front), abs(face)) > EPS or not j0 < p <= j1+EPS:
        raise ValueError("require a seated nut and rod tip inside the coupling wall")
    patch = _patch(_faces(joint, 0.), _faces(nut, 0.))
    if patch["area_mm2"] <= EPS or _common(joint, nut) > EPS:
        raise ValueError("nut and coupling do not seat cleanly")
    nose = _nose_profile(rod, (0., 0., 0.), diameter/2, pilot/2, p)
    if not nose:
        raise ValueError("cannot establish the full diameter behind the rod tip")
    root = _full_diameter_limit(rod, (0., 0., 0.), p, diameter, nose["taper_mm"], q.external_length_mm)
    rings = explain_seat(dict(tip_to_joint_plane_mm=0., inferred_extension_mm=p,
                              seated=dict(diameter_mm=diameter), bore_mm=pilot), rod, nut, joint)
    g = dict(projection_mm=p, rod_diameter_mm=diameter, tap_mm=back, nut_height_mm=-rear,
             external_length_mm=q.external_length_mm, full_diameter_limit_mm=root,
             nut_wall_mm=[n0, n1], joint_wall_mm=[j0, j1], tip_loss_mm=nose["taper_mm"],
             pitch_mm=ext_thread(q.rod_thread)[1], seat_contact=patch,
             joint_pilot_mm=pilot, nut_bore_mm=bore)
    g["straight_overlap_mm"] = {name: max(0., min(end, p-nose["taper_mm"])-max(start, p-root))
                                for name, start, end in (("joint", j0, j1), ("nut", n0, n1))}
    return g, rings


def check_rod_coupling(q, snapshot, load):
    from .learn.layout_neighbors import body_inventory
    from .learn.occurrences import installed_occurrences

    q = RodCoupling.model_validate(q)
    root, occurrences = installed_occurrences(q, snapshot)
    if snapshot.get("file", root) != root:
        raise ValueError("assembly root mismatch")
    scene = body_inventory(snapshot, occurrences, {k: k for k in occurrences})
    return study_coupling(q, scene, load)


def _midpoint(q, window, diameter, rod, nut, joint):
    from .ir.assembly_resolve import translate
    from .learn.step_pair import _mounted

    target = sum(window["range_mm"])/2
    trial = q.model_copy(deep=True)
    trial.guide.drive.projection_mm = target
    delta = target-q.guide.drive.projection_mm
    moved = _mounted(rod, translate(delta, 0., 0.)[:3])
    geometry, rings = _geometry(trial, diameter, moved, nut, joint)
    guide = plan_guided_handoff(dict(basis=q.basis, allowed_shift_mm=[q.shift_mm]*2,
                                     variants={"station": trial.guide}))
    if guide["nearest_shift_mm"] is None:
        raise ValueError("midpoint violates guide travel")
    cases, _ = _windows(trial, geometry, guide["variants"]["station"]["extension_range_mm"])
    if not all(row["current_meets_case"] for row in cases.values()):
        raise ValueError("remeasured midpoint does not satisfy every trial case")
    if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
        raise ValueError("unexpected material intersection at trial setting")
    return dict(projection_mm=target, rod_change_along_extension_mm=delta, locknut_change_mm=0.,
                geometry=geometry, rings=rings, guide=guide, cases=cases, motion_authorized=False)


def study_coupling(q, scene, load):
    binding, diameter, rod, nut, joint = _bind(q, scene, load)
    geometry, rings = _geometry(q, diameter, rod, nut, joint)
    guide = plan_guided_handoff(dict(basis=q.basis, allowed_shift_mm=[q.shift_mm]*2,
                                     variants={"station": q.guide}))
    issues = []
    pending = ["thread_form_and_tolerance", "hand_and_starts", "locking_and_torque",
               "strength_and_loading", "adjusted_motion_and_access"]
    if guide["nearest_shift_mm"] is None:
        issues.append("outside_guide_window")
    if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
        issues.append("unexplained_intersection")
    rod_size = ext_thread(q.rod_thread)[:2]
    if abs(rod_size[0]-diameter) > 1e-5:
        issues.append("rod_diameter_mismatch")
    for role, size in (("joint", q.joint_thread), ("nut", q.nut_thread)):
        if size is None:
            pending.append(role+"_thread_designation")
        elif ext_thread(size)[:2] != rod_size:
            issues.append(role+"_thread_mismatch")
    if not q.cases:
        pending.append("required_engagement_and_losses")
    cases, window = {}, None
    if not issues and q.cases:
        cases, window = _windows(q, geometry, guide["variants"]["station"]["extension_range_mm"])
        if not window:
            issues.append("no_shared_projection")
        if not all(r["current_meets_case"] for r in cases.values()):
            issues.append("current_setting_shortfall")
    midpoint = None
    if q.try_midpoint and window:
        try:
            midpoint = _midpoint(q, window, diameter, rod, nut, joint)
        except (ValueError, RuntimeError) as exc:
            issues.append("midpoint_unverified")
            pending.append(str(exc))
    return dict(status="hold", scope="conditional_straight_wall_limits", issues=issues,
                pending=pending, source=q.model_dump(mode="json"), binding=binding, guide=guide,
                geometry=geometry, rings=rings, cases=cases, shared_window=window, midpoint=midpoint, thread_verified=False,
                load_verified=False, motion_authorized=False, purchase_authorized=False, production_release=False)

"""Relate a placed fork and coupler to the measured retracted piston frame."""
import math

from ..cylinder_tools import _end
from ..fork_drive import drive_budget
from ..installed_tools import _faces
from ..ir.assembly_resolve import apply, invert_rigid, matmul, translate
from ..jaw_contact import _patch
from ..rod_coupling import coupling_geometry
from ..standards import ext_thread
from ..traverse_trial import _walls
from .fork_joint import check_fork
from .step_pair import _bounds, _common, _mounted, _volume
from .step_scene import EPS


def _window(j, frame, body):
    """Check the registered STEP against the same three bands used for the fork."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .pad_support import _boolean
    from .step_access import _cylinder

    axis = frame[0][:3]
    sign = 1 if math.sumprod(axis, j.axis) > 0 else -1
    if math.dist(axis, [sign*x for x in j.axis]) > 1e-8:
        raise ValueError("drive direction differs from fork axis")
    x, y, z = apply(frame, j.origin_mm)
    if math.hypot(y, z) > EPS:
        raise ValueError("offset cylinder and coupler axes")
    limits = sorted(x+sign*t for t in j.window_mm)
    bands = [j.shoulders.lower, j.shoulders.upper][::sign]
    start, end = [v[0] for v in _bounds(body)]
    a, b = limits
    walls = [w for w in _walls(body, 0, inner=False) if math.hypot(*w[:2]) <= EPS
             and abs(w[3]-a) <= EPS and abs(w[4]-b) <= EPS]
    if len(walls) != 1 or walls[0][2] > j.neck_diameter_mm+EPS or not start < a < b < end:
        raise ValueError("joint STEP neck or window differs from fork gauge")

    def cylinder(r, low, high):
        return _cylinder((0., 0., 0.), (1., 0., 0.), r, low, high)

    # The fitted STEP may have different ends. Require enough circular land
    # on both, even if the swept envelope has extra radial stock.
    for band, plane, outer in zip(bands, limits, (start, end)):
        if abs(outer-plane) > band.thickness_mm+EPS:
            raise ValueError("shoulder thickness exceeds gauge")
        inner = j.neck_diameter_mm/2+j.shoulders.edge_loss_mm
        radius = band.land_diameter_mm/2-j.shoulders.edge_loss_mm
        if radius <= inner+EPS:
            raise ValueError("empty shoulder bearing ring")
        lo, hi = sorted((outer, plane))
        mask = _boolean(BRepAlgoAPI_Cut(cylinder(radius, lo, hi), cylinder(inner, lo-1, hi+1)))
        area = _patch(_faces(body, plane), _faces(mask, plane))["area_mm2"]
        if not math.isclose(area, math.pi*(radius**2-inner**2), rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError("incomplete shoulder bearing ring")
    envelopes = [(bands[0].diameter_mm, start, a), (j.neck_diameter_mm, a, b),
                 (bands[1].diameter_mm, b, end)]
    covered = math.fsum(_common(body, cylinder(d/2+EPS, lo, hi)) for d, lo, hi in envelopes)
    if not math.isclose(covered, _volume(body), rel_tol=1e-7, abs_tol=1e-5):
        raise ValueError("joint STEP protrudes beyond fork gauge")
    return sign, start


def _travel(q, scene, fork, rod, nut, receiver, budget):
    """Nominal sliding groups. Avoid testing a working piston against its own bore."""
    from .translation import check_translation

    low, high = budget["required_extensions_mm"]
    if low < 0 or high > budget["stroke_mm"]:
        return dict(status="outside_stroke")
    fixed = {key: s for key, s in scene.items() if key != "Rod"}
    seating = budget["seating_extension_mm"]
    rear, front = budget["reversal_gaps_mm"]

    def sweep(bodies, obstacles, a, b):
        return check_translation(bodies, obstacles, [(a, 0., 0.), (b, 0., 0.)], EPS, 512)

    checks = dict(fork_frame=sweep({"fork": fork}, fixed, *q.travel_mm),
                  head_frame=sweep({"joint": receiver, "nut": nut}, fixed, low-seating, high-seating),
                  reversal=sweep({"rod": rod, "nut": nut}, {"fork": fork}, -rear, front))
    return dict(status="clear" if all(c["status"] == "clear" for c in checks.values()) else "review",
                scope="nominal_external_cylinder_and_fork_only", numerical_floor_mm=EPS, checks=checks)


def check_drive(q, solids, fork, joint):
    info, _, nut, scene = _end(q.cylinder, solids, q.tip_sample_mm)
    frame = matmul(info["frame_mm"], invert_rigid(q.backing_from_cylinder_mm))
    placed = _mounted(fork, q.fork.backing_from_part_mm[:3])
    j = q.fork.fork_joint
    report = check_fork(placed, j, None)
    if report["failures"] or _common(placed, joint):
        raise ValueError("require a clear reference fork and shoulder gauge")
    body = _mounted(joint, frame[:3])
    sign, gap = _window(j, frame, body)
    p = q.cylinder.projection_mm
    seated = _mounted(nut, translate(p, 0., 0.)[:3])
    receiver = _mounted(body, translate(-gap, 0., 0.)[:3])

    local_fork = _mounted(placed, frame[:3])

    def measure(projection):
        rod = _mounted(scene["Rod"], translate(projection, 0., 0.)[:3])
        geometry, hits = coupling_geometry(q, projection, info["diameter_mm"], rod, seated, receiver)
        limits = drive_budget(q, geometry, gap, sign, report["axial"]["fork_span_mm"])
        path = _travel(q, scene, local_fork, _mounted(rod, translate(gap, 0., 0.)[:3]),
                       _mounted(seated, translate(gap, 0., 0.)[:3]), body, limits)
        return geometry, hits, limits, path

    g, rings, budget, travel = measure(p)
    issues = []
    pending = ["assembly_poses_and_configurations", "joint_step_provenance", "thread_form_and_tolerance",
               "hand_and_starts", "locking_and_torque", "strength_and_loading", "guides_and_stops",
               "cylinder_motion_and_tool_clearances", "fork_mount_and_neighbor_checks"]
    size = ext_thread(q.rod_thread)[:2]
    if abs(size[0]-info["diameter_mm"]) > EPS:
        issues.append("rod_diameter_mismatch")
    for role, thread in (("joint", q.joint_thread), ("nut", q.nut_thread)):
        if thread is None:
            pending.append(role+"_thread_designation")
        elif ext_thread(thread)[:2] != size:
            issues.append(role+"_thread_mismatch")
    if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
        issues.append("unexplained_intersection")
    if issues:
        budget["shared_projection"] = None
    elif not budget["shared_projection"]:
        issues.append("no_shared_projection")
    if not all(c["current_meets_case"] for c in budget["cases"].values()):
        issues.append("current_setting_shortfall")
    if travel["status"] != "clear":
        issues.append("current_travel_unverified")
    midpoint = None
    window = budget["shared_projection"]
    if window and window["single_setting"]:
        issues.append("no_adjustment_width")
    elif window and q.try_midpoint:
        target = sum(window["range_mm"])/2
        try:
            trial, hits, limits, path = measure(target)
            if (path["status"] != "clear" or not all(c["current_meets_case"] for c in limits["cases"].values())
                    or not all(hits[k]["confined_to_ring"] for k in ("joint", "internal_nut"))):
                raise ValueError("midpoint failed geometry or travel recheck")
            midpoint = dict(projection_mm=target, rod_change_along_extension_mm=target-p,
                            geometry=trial, rings=hits, budget=limits, travel=path, motion_authorized=False)
        except (ValueError, RuntimeError) as exc:
            issues.append("midpoint_unverified")
            pending.append(str(exc))
    if j.identity:
        pending.extend(j.identity.review()["issues"])
    else:
        pending.append("joint_identity_unknown")
    return dict(status="hold", scope="conditional_fork_drive_limits", basis=q.basis,
                issues=issues, pending=pending, cylinder=info, extension_direction=frame[0][:3],
                fork=report, geometry=g, rings=rings, budget=budget, travel=travel, midpoint=midpoint,
                joint_step_sha256=q.joint_sha256, fork_step_sha256=q.fork.sha256,
                thread_verified=False, load_verified=False, motion_authorized=False,
                purchase_authorized=False, production_release=False)

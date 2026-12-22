"""Infer opposing axial contacts and prove a local change of bearing direction."""
import base64
import gzip
import hashlib
import math
from decimal import Decimal, ROUND_CEILING

from ..cylinder_tools import _end
from ..ir.assembly_resolve import apply, invert_rigid, matmul, translate
from ..jaw_contact import _patch
from ..jaw_pickup import _face_area
from ..rod_coupling import coupling_geometry
from ..standards import ext_thread
from ..traverse_trial import _walls
from .bank_dampers import check_dampers
from .bank_guides import fit_guides
from .bank_pickup import plan_pickup
from .bank_stroke import EPS, _layout, _move, _offset, _register, _seat, _sweep
from .bench_export import _match, _roundtrip
from .channel_export import _solid
from .contact_sweep import contact_sweep
from .locator_walls import _items
from .port_bank import _read
from .step_pair import _bounds, _common, _cross, _mounted, _volume
from .translation import _gap, check_translation


def _planes(shape):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    groups = {}
    for face in _items(shape, TopAbs_FACE, "Face"):
        ad = BRepAdaptor_Surface(face)
        if ad.GetType() != GeomAbs_Plane:
            continue
        normal = ad.Plane().Axis().Direction().X()
        if abs(abs(normal)-1) > 1e-12:
            continue
        sign = -1 if face.Orientation() == TopAbs_REVERSED else 1
        x = round(ad.Plane().Location().X(), 6)
        groups.setdefault((x, int(round(sign*normal))), []).append(face)
    return groups


def _contacts(fork, joint):
    length = round(_bounds(joint)[1][0], 6)
    necks = [w for w in _walls(joint, 0, inner=False)
             if math.hypot(*w[:2]) < EPS and w[3] > EPS and w[4] < length-EPS]
    if len(necks) != 1:
        raise ValueError("expected one cylindrical neck between two shoulders")
    _, _, diameter, a, b = necks[0]
    if not EPS < a < b < length-EPS:
        raise ValueError("invalid shoulder order")
    fork_planes, joint_planes = _planes(fork), _planes(joint)
    contacts = {}
    for name, x, sign in (("extend", a, 1), ("retract", b, -1), ("nose", length, 1)):
        faces = joint_planes.get((x, sign), [])
        hits = []
        for (y, direction), targets in fork_planes.items():
            if direction != -sign or (y-x)*sign < -EPS:
                continue
            moved = [_move(f, (y-x, 0., 0.)) for f in faces]
            area = _patch(moved, targets)["area_mm2"]
            if area > EPS:
                hits.append(dict(gap_mm=max(0., (y-x)*sign), joint_x_mm=x, fork_x_mm=y, area_mm2=area))
        if not hits:
            raise ValueError("missing opposed axial patch for "+name)
        contacts[name] = min(hits, key=lambda row: row["gap_mm"])
    if contacts["extend"]["fork_x_mm"] >= contacts["retract"]["fork_x_mm"]-EPS:
        raise ValueError("expected one captive fork inside the neck window")
    return contacts, diameter


def _radial_gap(fork, start, end, radius):
    """Only material within the swept neck span limits radial clearance."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt

    lo, hi = _bounds(fork)
    slab = BRepPrimAPI_MakeBox(gp_Pnt(start, lo[1]-1, lo[2]-1), gp_Pnt(end, hi[1]+1, hi[2]+1)).Shape()
    op = BRepAlgoAPI_Common(fork, slab)
    if not op.IsDone():
        raise ValueError("cannot isolate neck window")
    axis = BRepBuilderAPI_MakeEdge(gp_Pnt(start, 0, 0), gp_Pnt(end, 0, 0)).Edge()
    gaps = [_gap(axis, s)-radius for s in _items(op.Shape(), TopAbs_SOLID, "Solid")]
    if not gaps:
        raise ValueError("no fork material in neck window")
    return min(gaps)


def _review(q, fork, joint):
    contacts, diameter = _contacts(fork, joint)
    front, rear = contacts["extend"], contacts["retract"]
    free = contacts["nose"]["gap_mm"]-front["gap_mm"]
    failures = []
    neck_clearance = _radial_gap(fork, front["joint_x_mm"]-rear["gap_mm"],
                                 rear["joint_x_mm"]+front["gap_mm"], diameter/2)
    if neck_clearance < q.neck_clearance_mm-EPS:
        failures.append("neck_clearance")
    if free < q.floor_gap_mm+q.axial_loss_mm-EPS:
        failures.append("nose_at_floor" if abs(free) <= EPS else "floor_gap")
    if min(front["area_mm2"], rear["area_mm2"]) < q.min_patch_mm2:
        failures.append("shoulder_area")
    travel = front["gap_mm"]+rear["gap_mm"]
    first = _move(joint, (-rear["gap_mm"], 0., 0.))
    path = contact_sweep(first, fork, (travel, 0., 0.))
    if path["status"] != "no_nominal_overlap":
        failures.append("reversal_sweep")
    return dict(contacts=contacts, neck_diameter_mm=diameter, neck_clearance_mm=neck_clearance, lost_motion_mm=travel,
                residual_floor_gap_mm=free, required_floor_gap_mm=q.floor_gap_mm+q.axial_loss_mm,
                sweep=path, failures=failures)


def _floor_web(fork, x, thickness):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    faces = _planes(fork).get((round(x, 6), -1), [])
    if len(faces) != 1:
        raise ValueError("cannot identify revised floor")
    lo, hi = _bounds(faces[0])
    web = BRepPrimAPI_MakeBox(gp_Pnt(x, lo[1], lo[2]), gp_Pnt(x+thickness, hi[1], hi[2])).Shape()
    if not math.isclose(_common(fork, web), _volume(web), rel_tol=1e-7, abs_tol=EPS):
        raise ValueError("insufficient uninterrupted stock behind the floor")


def _relieve(q, fork, before):
    """Widen the rear wall of a through slot with a straight pass and round ends."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .step_access import _cylinder

    spec = q.relief
    x = before["contacts"]["nose"]["fork_x_mm"]
    floor = _planes(fork).get((x, -1), [])
    if len(floor) != 1:
        raise ValueError("require one through-slot floor")
    lo, hi = _bounds(floor[0])
    area = (hi[1]-lo[1])*(hi[2]-lo[2])
    if not math.isclose(area, _face_area(floor[0]), rel_tol=1e-6, abs_tol=EPS):
        raise ValueError("require an uninterrupted rectangular floor")
    step = Decimal(str(spec.increment_mm))
    missing = Decimal(str(q.floor_gap_mm))+Decimal(str(q.axial_loss_mm))-Decimal(str(round(
        before["residual_floor_gap_mm"], 6)))
    depth = float((missing/step).to_integral_value(rounding=ROUND_CEILING)*step)
    radius = spec.cutter_radius_mm
    if not EPS < depth < radius or depth > spec.max_depth_mm:
        raise ValueError("relief beyond the declared trial depth or tool radius")
    center = x+depth-radius
    if center-radius <= before["contacts"]["retract"]["fork_x_mm"]+EPS:
        raise ValueError("tool would reach the opposite fork face")
    bounds = _bounds(fork)
    start, end = bounds[0][1]-1., bounds[1][1]+1.
    tool = BRepPrimAPI_MakeBox(gp_Pnt(center-radius, start, lo[2]), gp_Pnt(center+radius, end, hi[2])).Shape()
    tools = [tool]+[_cylinder((center, 0., z), (0., 1., 0.), radius, start, end) for z in (lo[2], hi[2])]
    cut = fork
    for mask in tools:
        op = BRepAlgoAPI_Cut(cut, mask)
        if not op.IsDone():
            raise ValueError("failed to cut trial relief")
        cut = _solid(op.Shape())
    removed = _volume(fork)-_volume(cut)
    if removed < area*depth-EPS or removed > (area+2*radius*(hi[1]-lo[1]))*depth+EPS:
        raise ValueError("unexpected removal outside the proposed relief")
    _floor_web(cut, x+depth, spec.min_floor_web_mm)
    return cut, dict(depth_mm=depth, removed_mm3=removed, tool_radius_mm=radius,
                     tool_centers_xz_mm=[[center, z] for z in (lo[2], hi[2])],
                     basis=spec.basis, rectangular_floor_web_mm=spec.min_floor_web_mm,
                     remaining_wall_verified=False, access_verified=False)


def _same_contacts(before, after, depth):
    for name in ("extend", "retract"):
        a, b = (r["contacts"][name] for r in (before, after))
        if any(abs(a[k]-b[k]) > EPS for k in ("area_mm2", "gap_mm", "fork_x_mm")):
            raise ValueError("changed fork bearing surface")
    if abs(after["residual_floor_gap_mm"]-before["residual_floor_gap_mm"]-depth) > EPS:
        raise ValueError("incorrect relief depth")


def _axis(q, d, info, mounted, joint):
    frame = matmul(info["frame_mm"], invert_rigid(d.pose_mm))
    original = _mounted(joint, matmul(frame, d.joint_pose_mm)[:3])
    entry = _bounds(original)[0][0]
    projection = q.cylinder.projection_mm
    seating = entry+projection
    if abs(seating-d.reference_mm) > EPS:
        raise ValueError("declared reference disagrees with installed joint and nut")
    axis = frame[0][:3]
    side = d.through_axis
    if abs(math.sumprod(axis, side)) > 1e-9:
        raise ValueError("slot through axis must be perpendicular to rod")
    origin = apply(invert_rigid(frame), (entry, 0., 0.))
    local = [[*u, -math.sumprod(origin, u)] for u in (axis, side, _cross(axis, side))]+[[0., 0., 0., 1.]]
    link = _mounted(joint, matmul(local, d.joint_pose_mm)[:3])
    fork = _mounted(mounted[d.fork], local[:3])
    return seating, local, link, fork


def _evaluate(q, d, bound, info, bodies, source):
    seating, frame, joint, fork = _axis(q, d, info, bodies, source)
    seat = translate(seating, 0., 0.)
    nut, rod = [_mounted(bodies[bound[k]], matmul(seat, frame)[:3]) for k in ("nut", "rod")]
    geometry, rings = coupling_geometry(q, q.cylinder.projection_mm, info["diameter_mm"], rod, nut, joint)
    report = _review(q, fork, joint)
    contacts = report["contacts"]
    low, high = -contacts["retract"]["gap_mm"], contacts["extend"]["gap_mm"]
    required = [seating+low, seating+d.work_mm+high]
    margin = [required[0]-(d.retract_reserve_mm or 0.)-q.axial_loss_mm,
              q.cylinder.stroke_mm-required[1]-(d.extend_reserve_mm or 0.)-q.axial_loss_mm]
    clearance = check_translation({"rod": rod, "nut": nut}, {"fork": fork},
                                  [(low, 0., 0.), (high, 0., 0.)], EPS, 128)
    result = dict(occurrence=d.occurrence, fork=d.fork, seating_mm=seating, required_extensions_mm=required,
                  margins_mm=margin, original=report, geometry=geometry, rings=rings, rod_to_fork=clearance,
                  local_from_assembly_mm=frame, issues=[], change=None, thread_verified=False)
    issues = result["issues"]
    if min(margin) < -EPS:
        issues.append("stroke_margin")
    if clearance["status"] != "clear":
        issues.append("rod_to_fork")
    if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
        issues.append("unexplained_overlap")
    if not issues and q.relief and report["failures"] in (["nose_at_floor"], ["floor_gap"]):
        try:
            cut, change = _relieve(q, fork, report)
            revised = _review(q, cut, joint)
            _same_contacts(report, revised, change["depth_mm"])
            result.update(change=change, revised=revised)
            fork, report = cut, revised
        except ValueError as exc:
            result["relief_rejected"] = str(exc)
    issues.extend(report["failures"])
    if not issues and q.export_step and not q.travel:
        trial = {"Fork": fork, "Coupler": _move(joint, (high, 0., 0.)),
                 "Nut": _move(nut, (high, 0., 0.)), "Rod": _move(rod, (high, 0., 0.))}
        opened, data = _roundtrip(trial)
        reopened = _review(q, opened["Fork"], _move(opened["Coupler"], (-high, 0., 0.)))
        _same_contacts(report, reopened, 0.)
        if result["change"]:
            _floor_web(opened["Fork"], reopened["contacts"]["nose"]["fork_x_mm"], q.relief.min_floor_web_mm)
        if reopened["failures"]:
            raise ValueError("lost reversal clearance on STEP readback")
        result["local_trial"] = dict(scope="extension_contact_in_rod_frame", readback=reopened,
                                     bounds_mm={k: _bounds(s) for k, s in opened.items()},
                                     sha256=hashlib.sha256(data).hexdigest(),
                                     step_base64=base64.b64encode(data).decode("ascii"), production_release=False)
    return result, fork, joint


def _install(bodies, drives, studies):
    """Keep the followers at the reference, and seat each joint on its retracted rod."""
    installed = bodies.copy()
    for i, (d, (row, fork, joint)) in enumerate(zip(drives, studies, strict=True)):
        pose = invert_rigid(row["local_from_assembly_mm"])
        contact = row.get("revised", row["original"])
        d.update(joint=f"coupler/{i}", fork=row["fork"], play_mm=contact["lost_motion_mm"],
                 reference_mm=row["required_extensions_mm"][0])
        installed[d["fork"]] = _mounted(fork, pose[:3])
        installed[d["joint"]] = _move(_mounted(joint, pose[:3]), _offset(d["axis"], -row["seating_mm"]))
    return installed


def _readback(q, end, drive, row, diameter):
    """Map all four reopened solids back to the original contact measurement frame."""
    extension = q.cylinder.stroke_mm-row["seating_mm"]
    before = row.get("revised", row["original"])
    high = before["contacts"]["extend"]["gap_mm"]

    def local(key, delta):
        pose = matmul(translate(-delta, 0., 0.), row["local_from_assembly_mm"])
        return _mounted(end[drive[key]], pose[:3])

    fork = local("fork", extension-high)
    joint, rod, nut = [local(k, extension) for k in ("joint", "rod", "nut")]
    after = _review(q, fork, joint)
    _same_contacts(before, after, 0.)
    if after["failures"] or abs(after["neck_clearance_mm"]-before["neck_clearance_mm"]) > EPS:
        raise ValueError("lost installed reversal clearance on STEP readback")
    if row["change"]:
        _floor_web(fork, after["contacts"]["nose"]["fork_x_mm"], q.relief.min_floor_web_mm)
    geometry, rings = coupling_geometry(q, q.cylinder.projection_mm, diameter, rod, nut, joint)
    for name in ("joint", "nut"):
        if abs(geometry["straight_overlap_mm"][name]-row["geometry"]["straight_overlap_mm"][name]) > EPS:
            raise ValueError("changed installed joint overlap")
    if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
        raise ValueError("unexplained overlap on installed joint readback")
    return dict(occurrence=drive["occurrence"], reversal=after, geometry=geometry, rings=rings)


def _payload(data):
    """Keep the transport limit on larger installed trials without splitting the assembly."""
    if len(data) <= 8 << 20:
        return dict(step_base64=base64.b64encode(data).decode("ascii"))
    compressed = gzip.compress(data, compresslevel=3, mtime=0)
    if len(compressed) > 8 << 20:
        raise ValueError("compressed installed STEP exceeds 8 MiB")
    return dict(step_gzip_base64=base64.b64encode(compressed).decode("ascii"))


def _travel(q, bodies, drives, studies, diameter, guide_sources, damper_sources):
    spec = q.travel
    length = q.cylinder.stroke_mm
    required = spec.gap_mm+spec.loss_mm
    report = dict(status="hold", required_mm=required, scope="external_parallel_travel_with_free_play",
                  initial=None, trial=None, production_release=False, motion_authorized=False)
    if any(row["issues"] for row, _, _ in studies):
        return dict(report, reason="local_reversal")
    if spec.seating:
        fixed = {spec.seating.member, spec.seating.support}
        if any(fixed.intersection((d["rod"], d["nut"], d["housing"])) for d in drives):
            raise ValueError("cannot reseat a cylinder member")
    bodies = _install(bodies, drives, studies)
    report["axes"] = [dict(occurrence=d["occurrence"], joint=d["joint"], fork=d["fork"], play_mm=d["play_mm"],
                           follower_range_mm=[-d["reference_mm"]-d["play_mm"], length-d["reference_mm"]],
                           follower_at_retract_mm=-d["reference_mm"],
                           follower_at_extend_mm=length-d["reference_mm"]-d["play_mm"]) for d in drives]

    if spec.guides:
        if not guide_sources:
            raise ValueError("missing rail and block sources")
        report["guides"] = fit_guides(spec.guides, guide_sources, bodies, drives, report["axes"])
        if not report["guides"]["nominal_clear"]:
            return dict(report, reason="guide_travel")

    def forward(items):
        return _sweep(_layout(items, drives, 0.), drives, length, required, spec.sample_limit)

    path = report["initial"] = forward(bodies)
    if spec.seating and path["status"] == "blocked" and spec.seating.member in path.get("pair", ()):
        bodies, adjustment = _seat(spec.seating, bodies, drives)
        path = forward(bodies)
        report["trial"] = dict(adjustment=adjustment, sweep=path)
    report["status"] = path["status"]
    if path["status"] == "clear" and spec.dampers:
        report["dampers"] = check_dampers(spec.dampers, damper_sources, drives, report["axes"], bodies,
                                          q.export_step, length, required, spec.sample_limit, report.get("guides"))
        return dict(report, status="hold", reason="damper_review")
    if path["status"] != "clear" or not q.export_step:
        return report
    # At full extension the other shoulder carries the fork.
    pushing = [dict(d, reference_mm=d["reference_mm"]+d["play_mm"]) for d in drives]
    end, data = _roundtrip(_layout(bodies, pushing, length), max_bytes=12 << 20)
    seating = None
    if report["trial"]:
        _, seating = _seat(spec.seating, end, drives)
        if math.hypot(*seating["shift_mm"]) > EPS:
            raise ValueError("lost seating on coupled travel readback")
    checks = [_readback(q, end, d, row, diameter) for d, (row, _, _) in zip(drives, studies, strict=True)]
    if spec.guides:
        restored = fit_guides(spec.guides, None, end, drives, report["axes"], extended=True)
        if not restored["nominal_clear"]:
            raise ValueError("lost guide travel on STEP readback")
        report["guide_readback"] = restored
    reverse = _sweep(end, drives, -length, required, spec.sample_limit)
    report["status"] = reverse["status"]
    report["readback"] = dict(joints=checks, seating=seating, reverse=reverse)
    if reverse["status"] == "clear":
        report["extended"] = dict(position_mm=length, bounds_mm={k: _bounds(s) for k, s in end.items()},
                                  **_payload(data), step_bytes=len(data),
                                  sha256=hashlib.sha256(data).hexdigest(), production_release=False)
    return report


def check_reversal(q, trial, source, joint, guide_sources=None, damper_sources=None, *, transfer_check=None):
    shapes = _read(len(q.bounds_mm), trial)
    indices = _match(shapes, [sum(box, ()) for box in q.bounds_mm.values()])
    bodies = {k: shapes[i] for k, i in zip(q.bounds_mm, indices, strict=True)}
    cylinder = _read(q.cylinder.body_count, source)
    _, drives = _register(q, bodies, cylinder)
    pickup = None
    transfer = None
    if q.pickup:
        pickup = plan_pickup(q.pickup, drives, bodies)
        if t := q.transfer:
            if not transfer_check:
                raise ValueError("missing transverse drive sources")
            if any(k in (d["nut"], d["rod"], d["housing"]) for k in (t.fork, t.backing) for d in drives):
                raise ValueError("cannot assign bank cylinder to transverse drive")
            transfer = transfer_check(t, q.pickup, pickup, bodies)
        resolved = []
        for d, drive, head in zip(q.drives, drives, pickup["heads"], strict=True):
            work = head["work_mm"]
            if d.work_mm is not None and abs(d.work_mm-work) > q.pickup.tolerance_mm:
                raise ValueError("specified work_mm conflicts with pickup registration")
            resolved.append(d.model_copy(update={"work_mm": work}))
            drive.update(working_range_mm=[d.reference_mm, d.reference_mm+work],
                         extension_reserve_mm=q.cylinder.stroke_mm-d.reference_mm-work)
        # Only local damper diagnostics may be exported if contact or orientation is unresolved.
        allow = bool(q.travel and q.travel.dampers) or not (transfer or any(h["issues"] for h in pickup["heads"]))
        q = q.model_copy(update=dict(drives=resolved, export_step=q.export_step and allow))
    info, _, _, _ = _end(q.cylinder, cylinder, q.tip_sample_mm)
    if abs(ext_thread(q.rod_thread)[0]-info["diameter_mm"]) > EPS:
        raise ValueError("rod designation conflicts with measured diameter")
    link, = _read(1, joint)
    studies = [_evaluate(q, d, registered, info, bodies, link)
               for d, registered in zip(q.drives, drives, strict=True)]
    rows = [row for row, _, _ in studies]
    travel = _travel(q, bodies, drives, studies, info["diameter_mm"], guide_sources, damper_sources) if q.travel else None
    if pickup and travel and travel["status"] == "clear" and (transfer or any(h["issues"] for h in pickup["heads"])):
        travel.update(status="hold", reason="transfer_review" if transfer else "pickup_review")
    return dict(status="hold", basis=q.basis, input_sha256=q.sha256, joint_sha256=q.joint.sha256,
                scope=travel["scope"] if travel else "local_captive_joint_reversal_only", drives=rows,
                travel=travel, production_release=False, **({"pickup": pickup} if pickup else {}),
                **({"transfer": transfer} if transfer else {}),
                motion_authorized=False, purchase_authorized=False, full_stroke_verified=False,
                load_sharing_verified=False)

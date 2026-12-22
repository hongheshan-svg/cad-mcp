"""Measure source heads and verify installed direct-bearing socket trials."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import translate
from ..plate_fasteners import bearing_limits, screen_screw
from ..selection_order import screening_only
from .bench_export import _roundtrip
from .pad_support import _area, _boolean
from .plate_installation import _faces, _guide, _projecting_parts
from .port_body import _residual
from .socket_head import socket_head
from .socket_profile import measure_socket, read_socket
from .step_pair import _common, _mounted
from .translation import _distance


def _sample(screw, load, seen, row):
    ref = screw.socket_step
    # Never trust a new file simply because it claims an already-seen digest.
    key = ref.file, ref.sha256
    if key not in seen:
        seen[key] = measure_socket(*read_socket(load(ref)))
    source = seen[key]
    dims = source["params"]
    length = screw.length.nominal_mm
    row["sample"] = dict(sha256=ref.sha256, dimensions=dims, bottom=source["bottom"],
                         auxiliary_count=source["auxiliary_count"], shorter_trial=screw.shorter_trial,
                         trial_length_mm=length, thread_verified=False)
    if (abs(dims["diameter"]-screw.thread.diameter_mm) > 1e-6 or
            dims["head_diameter"] > screw.head_diameter_max_mm+1e-6 or
            dims["head_height"] > screw.head_height_max_mm+1e-6 or
            screw.bearing_outer_min_mm > dims["head_diameter"]+1e-6):
        row["holds"].append("sample_envelope")
    if (length >= dims["length"] if screw.shorter_trial else abs(length-dims["length"]) > 1e-6):
        row["holds"].append("sample_length")
    if screw.thread.full_form_mm and screw.thread.full_form_mm[0] < dims["tip_chamfer"]-1e-6:
        row["holds"].append("thread_in_chamfer")


def _exit(shapes, guide, track, sign):
    # A continued cylindrical wall alone does not distinguish a through
    # bore from a blind one. Recheck the opposite rim at the stated depth.
    z = sign*guide.straight_depth_mm
    moved = _mounted(shapes[guide.seat], translate(0., 0., -z)[:3])
    faces = list(_faces(moved, sign))
    if not all(_guide(moved, faces, xy, -sign, guide) for xy in track.rod_centers_mm):
        raise ValueError("unconfirmed through-seat exit")
    return [_mounted(obj, translate(0., 0., z)[:3]) for obj in _projecting_parts(moved, -sign)]


def _rear(scene, guide, track, tap, projection, sign, protrusions):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    conflicts = []
    radius = track.rod_max_mm/2+math.hypot(*track.rod_position_mm)
    obstacles = [(name, obj) for name, obj in scene.items() if name != guide.seat]
    obstacles.extend((guide.seat, obj) for obj in protrusions)
    for i, xy in enumerate(track.rod_centers_mm):
        axis = gp_Ax2(gp_Pnt(*xy, 0.), gp_Dir(0., 0., sign))
        probe = BRepPrimAPI_MakeCylinder(axis, radius, projection).Shape()
        for name, obj in obstacles:
            gap, overlap = _distance(probe, obj, (0.,)*3)
            if gap < tap.stop_reserve_mm+1e-6:
                conflicts.append(dict(index=i, member=name, gap_mm=gap, overlap_mm3=overlap))
    return conflicts


@screening_only
def screen_fasteners(spec, request, installation, access, part, shapes, load):
    groups, seen, trial = {}, {}, {}
    sign = 1 if installation.face == "top" else -1
    for track in request.tracks:
        group = track.group
        tap, guide = spec.taps[group], installation.guides[group]
        protrusions = _exit(shapes, guide, track, sign) if tap.end == "through" else []
        limits = bearing_limits(request, part, track, spec)
        rows, choices = {}, []
        for screw in tap.screws:
            code = screw.thread.part_no
            row = screen_screw(spec, track, guide, access.heads[group], part.thickness, limits, screw)
            _sample(screw, load, seen, row)
            if not row["holds"]:
                row["rear_obstructions"] = _rear(shapes, guide, track, tap, row["axial"]["projection_mm"][1],
                                                 sign, protrusions)
                if row["rear_obstructions"]:
                    row["holds"].append("rear_obstruction")
            rows[code] = row
            if not row["holds"]:
                choices.append(code)
        pick = tap.trial_part_no or (choices[0] if len(choices) == 1 else None)
        if pick in choices:
            trial[group] = pick
        groups[group] = dict(seat=guide.seat, end=tap.end, quantity=len(track.rod_centers_mm),
                             limits=limits, options=rows, feasible=choices, requested=tap.trial_part_no)
    return dict(groups=groups, trial=trial if len(trial) == len(groups) else {},
                basis=spec.basis, motion_authorized=False, thread_verified=False,
                unresolved=["螺纹、退刀、根部圆角和公差的实物依据", "实际载荷、预紧、防松、密封和工具匹配",
                            "未登记的零件、安装工艺和采购条件"])


def fastened_step(report, request, installation, plate, thickness, shapes):
    sign = 1 if installation.face == "top" else -1
    z = -thickness if sign == 1 else 0.
    objects = {"Plate": _mounted(plate, translate(0., 0., z)[:3])}
    objects.update({m.name: shapes[m.name] for m in installation.members if m.minimum_support_mm2})
    bindings = {}
    for track in request.tracks:
        group = track.group
        code = report["trial"][group]
        sample = report["groups"][group]["options"][code]["sample"]
        local = socket_head(**dict(sample["dimensions"], length=sample["trial_length_mm"]), bottom=sample["bottom"])
        for index, (x, y) in enumerate(track.rod_centers_mm):
            key = f"Screw{len(bindings)+1}"
            if key in objects:
                raise ValueError("duplicate installed screw name")
            pose = [[1., 0., 0., x], [0., -sign, 0., y], [0., 0., -sign, -sign*thickness]]
            objects[key] = _mounted(local, pose)
            bindings[key] = dict(group=group, index=index, code=code, seat=installation.guides[group].seat)
    reopened, data = _roundtrip(objects, max_bytes=24 << 20)
    for key, target in objects.items():
        if _residual(reopened[key], target) or _residual(target, reopened[key]):
            raise ValueError(f"{key} changed during fastened STEP export")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    offset = translate(0., 0., sign*thickness)[:3]
    outside, = _faces(_mounted(reopened["Plate"], offset), -sign)
    for key, entry in bindings.items():
        screw = reopened[key]
        land, = _faces(_mounted(screw, offset), sign)
        contact = _area(_boolean(BRepAlgoAPI_Common(land, outside)))
        head = _area(land)
        option = report["groups"][entry["group"]]["options"][entry["code"]]
        if contact+1e-6 < option["total_area_lower_mm2"] or contact > head+1e-6:
            raise ValueError("installed head contact inconsistent with bearing bounds")
        entry.update(nominal_contact_mm2=contact, nominal_head_land_mm2=head)
        for other, obj in reopened.items():
            if other == key:
                continue
            overlap = _common(screw, obj)
            if other == entry["seat"]:
                if overlap <= 0:
                    raise ValueError("missing projected thread engagement")
                entry["unmodeled_thread_overlap_mm3"] = overlap
            elif overlap > 1e-6:
                raise ValueError(f"unexpected screw overlap with {other}")
    return dict(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                screws=bindings, solids=list(objects), frame="plate_xy_contact_z_zero",
                thread_verified=False, production_release=False, scope="nominal_unthreaded_shanks_and_pilot_bores")

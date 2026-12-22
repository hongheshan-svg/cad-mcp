"""Screen paired gauges in a measured assembly with a separately verified seated rod."""
import math
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from .cylinder_tools import RetractedCylinder, _end, _screen
from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .guided_axis import AxisBudget
from .installed_trial import InstalledTrial, explain_seat, installed_trial
from .ir.assembly_resolve import invert_rigid, matmul, translate
from .ir.common import Strict
from .jaw_contact import _patch
from .jaw_fit import _each
from .learn.occurrences import installed_occurrences
from .learn.step_pair import _bounds, _common, _mounted
from .locknut_access import EPS, LocknutAccess, Size
from .rod_setting import _verify_pose
from .traverse_trial import _walls


class InstalledAxis(Strict):
    """Registration of a single direct guide in the normalized cylinder frame."""
    basis: Label
    rail_axis: Literal["X", "Y", "Z"]
    carriage_axis: Literal["X", "Y", "Z"]
    required_offsets_mm: tuple[float, float]
    budget: AxisBudget | None = None

    @model_validator(mode="after")
    def valid_window(self):
        a, b = self.required_offsets_mm
        if not (-1e9 <= a <= 0 <= b <= 1e9 and a < b):
            raise ValueError("require a nonempty travel interval covering the hypothesized seat")
        if self.budget and self.budget.stop_errors_mm:
            raise ValueError("installed guide screen does not register stops")
        return self


def _guide_request(q, frame, parts, boxes, seat):
    from .cylinder_trial import CylinderTrial
    from .guided_axis import GuidedAxis, plan_guided_axis

    axis = q.axis_study
    # Projecting an oblique world AABB onto the rod gives an outer bound,
    # which would overstate usable rail length. Only use exact axial extrema.
    k = max(range(3), key=lambda i: abs(frame[0][i]))
    if any(abs(frame[0][i]) > 1e-10 for i in range(3) if i != k):
        raise ValueError("require an axis-aligned assembly measurement for guide travel")

    def interval(path, direction):
        m = matmul(frame, parts[path][2])
        j = "XYZ".index(direction)
        if max(abs(m[i][j]) for i in (1, 2)) > 1e-10 or abs(abs(m[0][j])-1) > 1e-10:
            raise ValueError("guide and carriage directions must align with the cylinder")
        values = [frame[0][3]+frame[0][k]*box[n] for box in boxes[path] for n in (k, k+3)]
        return [round(min(values), 6), round(max(values), 6)]

    drive = GuidedAxis(basis=axis.basis, axis="X", extends_toward="+",
                       rail_mm=interval(q.rail_path, axis.rail_axis),
                       carriage_mm=interval(q.carriage_path, axis.carriage_axis),
                       retracted_tip_mm=0., mating_face_mm=seat, projection_mm=q.reference.projection_mm,
                       stroke_mm=q.reference.stroke_mm, required_offsets_mm=list(axis.required_offsets_mm))
    result = plan_guided_axis(drive, budget=axis.budget)
    result.update(pose_request=None, motion_authorized=False, stops_verified=False,
                  scope="axial_support_and_stroke_only")
    if not result["issues"]:
        trial = CylinderTrial(source=q.reference.source, body_count=q.reference.body_count,
                              offset_mm=0., drive=drive)
        result["pose_request"] = trial.model_dump(mode="json")
    return result


class CompactTrial(Strict):
    part_no: Label
    basis: Label
    extra_radial_mm: Size
    nose_extra_mm: Size
    width_step_mm: Size
    nose_step_mm: Size
    minimum_side_mm: Size
    saved: RouteExport | None = None


class InstalledTools(Strict):
    basis: Label
    structure: Label
    structure_sha256: Digest
    configuration: Label
    assembly_sha256: Digest
    cylinder_path: Label
    joint_path: Label
    rail_path: Label
    carriage_path: Label
    reference: RetractedCylinder
    tip_length_mm: Size
    access: LocknutAccess
    exports: dict[Label, RouteExport] = Field(min_length=2, max_length=64)
    posed: RouteExport | None = None
    compact: CompactTrial | None = None
    axis_study: InstalledAxis | None = None
    explain_overlaps: bool = False
    trial: InstalledTrial | None = None

    @model_validator(mode="after")
    def roles(self):
        if (len({self.cylinder_path, self.joint_path, self.rail_path, self.carriage_path}) != 4
                or self.cylinder_path in self.exports
                or not {self.rail_path, self.joint_path}.issubset(self.exports)):
            raise ValueError("require distinct cylinder, joint, rail and carriage plus joint and rail exports")
        a = self.access
        h = a.counterhold
        if not h or not h.saved or not a.saved or a.low or a.high or h.low or h.high or h.turn:
            raise ValueError("require two saved gauges without mounted trials")
        if self.compact and self.compact.part_no in (a.part_no, h.part_no):
            raise ValueError("compact gauge needs its own part number")
        if self.trial:
            t = self.trial
            if (not self.posed or (self.compact and not self.compact.saved)
                    or len(set(t.supports)) != len(t.supports)
                    or not set(t.supports) <= set(self.exports)-{self.rail_path, self.joint_path}
                    or not set(t.static_supports).issubset(t.supports)
                    or (t.printed_exports and not t.readback)):
                raise ValueError("check trial exports, supports and saved gauges")
        ids = [x.native_sha256 for x in (self.reference.source, self.posed, a.saved, h.saved,
                                         self.compact and self.compact.saved) if x]
        if len(set(ids)) != len(ids):
            raise ValueError("require independent cylinder and gauge files")
        return self


def _inventory(q, snapshot):
    parts, boxes = _placed_parts(q, snapshot, {**q.exports, q.cylinder_path: q.reference.source})
    if q.carriage_path not in parts:
        raise ValueError("require the selected carriage to be an active part")
    return parts, boxes


def _placed_parts(q, snapshot, exports):
    _, occurrences = installed_occurrences(q, snapshot, minimum=5, maximum=512)
    parts = {key: row for key, row in occurrences.items() if Path(row[0]).suffix.lower() == ".sldprt"}
    if not set(exports).issubset(parts):
        raise ValueError("require all selected components to be active parts")
    boxes = snapshot["part_bounds_mm"]
    if set(parts) != set(boxes) or sum(map(len, boxes.values())) > 2048:
        raise ValueError("incomplete or oversized solid inventory")
    for rows in boxes.values():
        if not rows or any(len(b) != 6 or not all(math.isfinite(x) for x in b)
                           or any(b[i] >= b[i+3] for i in range(3)) for b in rows):
            raise ValueError("invalid occurrence bounds")
    for key, ref in exports.items():
        file, cfg, _ = parts[key]
        if (snapshot["native_sha256"][file], cfg) != (ref.native_sha256, ref.configuration):
            raise ValueError("export does not match the instance configuration or digest")
    return parts, boxes


def _check_bounds(solids, transform, expected):
    remaining = list(expected)
    for obj in solids:
        lo, hi = _bounds(_mounted(obj, transform[:3]))
        candidates = [r for r in remaining if math.dist(r, (*lo, *hi)) < .001]
        if not candidates:
            raise ValueError("part geometry does not match the assembly body bounds")
        remaining.remove(candidates[0])
    if remaining:
        raise ValueError("missing bodies in export")


def _envelope(box, frame):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    # Preserve the orientation of the measured world box after changing axes.
    raw = BRepPrimAPI_MakeBox(gp_Pnt(*box[:3]), gp_Pnt(*box[3:])).Shape()
    return _mounted(raw, frame[:3])


def _candidate(access, proposal, rail, across):
    """Limit both outer nose corners to a disk inside the nearest rail envelope."""
    lo, hi = _bounds(rail)
    radius = math.hypot(*(max(0., lo[i], -hi[i]) for i in (1, 2)))
    limit = radius-access.clearance_mm-proposal.extra_radial_mm
    nose = math.ceil((across/math.sqrt(3)+access.clearance_mm+proposal.nose_extra_mm)
                     / proposal.nose_step_mm)*proposal.nose_step_mm
    width = 0.
    if limit > nose:
        raw = min(access.width_mm, 2*math.sqrt(limit**2-nose**2))
        width = math.floor(raw/proposal.width_step_mm)*proposal.width_step_mm
    opening = across+access.opening_allowance_mm
    side = (width-opening)/2
    report = dict(rail_radius_mm=radius, nose_limit_mm=limit, width_mm=width, nose_mm=nose,
                  side_mm=side, opening_mm=opening, strength_verified=False)
    if side < proposal.minimum_side_mm or nose > access.nose_mm:
        return None, dict(report, issues=["insufficient_side_or_reach"])
    tool = LocknutAccess(**dict(access.model_dump(), width_mm=width, nose_mm=nose,
                                 basis=proposal.basis, part_no=proposal.part_no, saved=proposal.saved))
    return tool, report


def _screen_pose(tool, info, scene, nut, gauge, counter):
    report = dict(diameter_mm=info["diameter_mm"])
    specs, pairs = _screen(tool, report, nut, scene, gauge, counter)
    report["pairs"] = [dict(rod_deg=a, nut_deg=b) for a, b in sorted(pairs)]
    return report, specs


def _faces(body, x):
    from OCP.TopAbs import TopAbs_FACE
    return [f for f in _each(body, TopAbs_FACE) if max(abs(v[0]-x) for v in _bounds(f)) < EPS]


def plan_installed(q, snapshot, load, records=None):
    """Check only the measured static arrangement and one hypothesized nut seat."""
    parts, boxes = _inventory(q, snapshot)
    solids = load(q.reference.source, q.reference.body_count)
    cylinder = parts[q.cylinder_path][2]
    _check_bounds(solids, cylinder, boxes[q.cylinder_path])
    info, _, nut, local = _end(q.reference, solids, q.tip_length_mm)
    frame = matmul(info["frame_mm"], invert_rigid(cylinder))
    extras, proxy = {}, {}
    for key, (_, _, placement) in parts.items():
        if key == q.cylinder_path:
            continue
        if key in q.exports:
            body, = load(q.exports[key], 1)
            _check_bounds([body], placement, boxes[key])
            extras["exact/"+key] = _mounted(body, matmul(frame, placement)[:3])
        else:
            for index, box in enumerate(boxes[key]):
                name = f"box/{index}/{key}"
                extras[name] = _envelope(box, frame)
                proxy[name] = key

    rail, joint = (extras["exact/"+p] for p in (q.rail_path, q.joint_path))
    joint_lo, _ = _bounds(joint)
    seat = round(joint_lo[0], 6)
    bores = [w for w in _walls(joint, 0) if math.hypot(*w[:2]) < EPS and w[2] < info["diameter_mm"]]
    from .learn.step_access import _cylinder
    travel = round(seat+q.reference.projection_mm, 6)
    if len(bores) != 1 or bores[0][3] >= travel or bores[0][4] < travel-EPS or bores[0][2] <= 2*EPS:
        raise ValueError("require a coaxial receiving bore covering the rod tip")
    # A lead-in chamfer can move the cylindrical wall off the seat. Verify
    # the whole bore core independently so a blind web cannot pass as a chamfer.
    core = _cylinder((0., 0., 0.), (1., 0., 0.), bores[0][2]/2-EPS, seat, travel)
    if _common(core, joint) > EPS:
        raise ValueError("obstruction ahead of the receiving bore")
    if not 0 < travel < q.reference.stroke_mm:
        raise ValueError("nut seating lies outside the available stroke")
    axis = info["cylinder"]["axis"]
    vector = [0.]*3
    vector[axis] = travel*info["cylinder"]["sign"]
    moved = translate(travel, 0., 0.)[:3]
    positioned = None
    if q.posed:
        if q.posed.configuration != q.reference.source.configuration:
            raise ValueError("cylinder configuration changed")
        positioned = _verify_pose(solids, load(q.posed, q.reference.body_count), info["cylinder"], vector, vector)
    seated = _mounted(nut, moved)
    rod = _mounted(local["Rod"], moved)
    patch = _patch(_faces(joint, seat), _faces(seated, seat))
    if patch["area_mm2"] <= EPS or _common(seated, joint) > EPS:
        raise ValueError("no unambiguous nut contact at the inferred seat")
    gauge, = load(q.access.saved, 1)
    counter, = load(q.access.counterhold.saved, 1)
    # A blocked nut path can stop the pair test before it examines the counterhold.
    from .jaw_contact import _difference
    from .locknut_access import _blank
    holder = q.access.counterhold
    if _difference(counter, _blank(holder, info["rod_across_mm"]+holder.opening_allowance_mm)) > EPS:
        raise ValueError("incorrect saved counterhold")
    environments = dict(local, **extras)
    original, _ = _screen_pose(q.access, info, environments, nut, gauge, counter)
    environments["Rod"] = rod
    fitted, _ = _screen_pose(q.access, info, environments, seated, gauge, counter)
    conflicts = []
    for name, obj in extras.items():
        if name == "exact/"+q.joint_path:
            continue
        for role, part in (("rod", rod), ("nut", seated)):
            if _common(obj, part) > EPS:
                conflicts.append(dict(part=role, obstacle=name, envelope_only=name in proxy))
    issues = ["unverified_joint_threads"]
    if conflicts:
        issues.append("rod_or_nut_obstruction")
    if not fitted["pairs"]:
        issues.append("baseline_tool_access")
    report = dict(status="hold", basis=q.basis, issues=issues, production_release=False,
                  reference_frame_mm=frame, assembly_from_reference_mm=invert_rigid(frame),
                  scope="captured_assembly_static_geometry", member_count=len(parts), proxy_bodies=proxy,
                  exact_occurrences=[q.cylinder_path, *q.exports], configuration=q.configuration,
                  assembly_sha256=q.assembly_sha256, saved=original, seated=fitted, conflicts=conflicts,
                  tip_to_joint_plane_mm=seat, inferred_extension_mm=travel, translation_mm=vector,
                  end_reserves_mm=[travel, q.reference.stroke_mm-travel], reopened=positioned,
                  seat_contact=patch, rod_joint_overlap_mm3=_common(rod, joint), bore_mm=bores[0][2],
                  bore_wall_start_mm=bores[0][3]-seat, bore_core_clear=True,
                  thread_verified=False, human_access_verified=False, torque_verified=False,
                  purchase_authorized=False, motion_authorized=False)
    if q.axis_study:
        guide = report["axis_study"] = _guide_request(q, frame, parts, boxes, seat)
        if not guide["pose_request"]:
            issues.append("travel_window_unproven")
            if q.trial:
                raise ValueError("resolve the requested travel window before a new assembly trial")
    if q.explain_overlaps or q.trial:
        rings = report["rings"] = explain_seat(report, rod, seated, joint)
        if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
            issues.append("unexplained_rod_overlap")
    if q.compact:
        candidate, trial = _candidate(q.access, q.compact, rail, info["nut_across_mm"])
        report["compact"] = trial
        if not candidate:
            if q.compact.saved:
                raise ValueError("cannot accept a saved gauge without feasible trial dimensions")
            return report
        saved = load(q.compact.saved, 1)[0] if q.compact.saved else None
        check, specs = _screen_pose(candidate, info, environments, seated, saved, counter)
        trial.update(screen=check, issues=[] if check["pairs"] else ["unproven_access"])
        if check["pairs"] and not conflicts:
            spec = specs["nut"]
            spec["part"].update(name="CompactGauge", title="锁母避让空间检具")
            sheet = spec["drawing"]
            sheet.update(model="CompactGauge")
            sheet["notes"][-1] = f"单侧壁厚 {trial['side_mm']:g}，实物圆角、强度和操作另核。"
            trial["specs"] = spec
    if q.trial:
        report["trial"] = installed_trial(q, report, parts, load, records)
    return report

"""Synchronous traverse inspection with a translating piston, nut and carriage."""
from copy import deepcopy
import math
from pathlib import Path

from pydantic import Field

from .cylinder_trial import match_bodies, recognize, signature
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .guided_axis import GuidedAxis, plan_guided_axis
from .ir import AssemblySpec
from .ir.assembly_resolve import matmul, rotate_xyz, translate
from .ir.common import Strict
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _common, _mounted
from .learn.translation import _distance, check_translation
from .traverse_guide import _guide_capture
from .traverse_trial import EPS


class TraverseEnd(Strict):
    cylinder: RouteExport
    trial_no: Label
    readback: GuideReadback | None = None


class TraverseMotion(Strict):
    basis: Label
    clearance_mm: float = Field(gt=0, le=1e4)
    low: TraverseEnd | None = None
    high: TraverseEnd | None = None


def _at_end(key, end, data, report, solids, group, row):
    export = end.cylinder
    posed, records = data
    order = match_bodies(solids, [signature(s) for s in posed], (group["rod"], group["nut"]),
                         row["local_translation_mm"])
    row["reopened_body_order"] = order
    asm = deepcopy(report["assembly"])
    files = dict(report["files"])
    name = Path(export.native).name
    for item in asm["components"]:
        if item["id"] == "Drive":
            prev = files.pop(item["source"].removeprefix("file:"))
            if (export.native_sha256 == prev["sha256"] or export.configuration != prev["configuration"]
                    or name.casefold() == item["source"].removeprefix("file:").casefold()):
                raise ValueError("require an independent posed cylinder of the same configuration")
            item["source"] = "file:"+name
        if item["id"] == "Block":
            item["place"]["offset"][0] += row["extension_mm"]
    if name.casefold() in {k.casefold() for k in files}:
        raise ValueError("duplicate posed component name")
    files[name] = dict(sha256=export.native_sha256, configuration=export.configuration)
    asm.update(name="Stroke"+key.title(), part_no=end.trial_no, title="横移工作端同步位置试装")
    row.update(assembly=AssemblySpec(**asm).model_dump(mode="json"), files=files)
    if end.readback:
        row["readback"] = _guide_capture(row, end.readback, records, row["guide_overlap_mm3"],
                                         report["travel"].get("continuous_penetration", False))


def plan_motion(trial, mounted, request, drive, plate, seat, rail, block, captures,
                bridge=None, bridge_data=None, fastening_data=None, probe_data=None, setting_data=None):
    report = mounted["guide"]
    if not report["readback"] or not report["saved_rail"]:
        raise ValueError("require a reopened five-component retracted assembly")
    if request.low and request.high and (request.low.trial_no == request.high.trial_no or
                                        request.low.cylinder.native_sha256 == request.high.cylinder.native_sha256):
        raise ValueError("use distinct poses and trial numbers")
    axis = GuidedAxis(**trial["after"]["request"])
    plan = plan_guided_axis(axis)
    if plan["issues"] or axis.extends_toward != "-" or not axis.required_offsets_mm:
        raise ValueError("require a feasible negative-extension working range")
    group = recognize(axis, drive)
    poses = {}
    for item in report["assembly"]["components"]:
        p = item["place"]
        poses[item["id"]] = matmul(translate(*p["offset"]), rotate_xyz(*p["rotate"]))[:3]
    matrix = poses["Drive"]
    if (group["housing"] != mounted["register"]["body"] or
            math.dist([r[group["axis"]]*group["sign"] for r in matrix], [1, 0, 0]) > 1e-8 or
            math.dist([r[3] for r in matrix[1:]], mounted["register"]["yz_mm"]) > EPS):
        raise ValueError("moving axis must coincide with the registered neck and point toward plate +X")
    fixed = {"Plate": plate, "Seat": _mounted(seat, poses["Seat"])}
    track = _mounted(rail, poses["Rail"])
    carriage = _mounted(block, poses["Block"])
    bodies = [_mounted(s, matrix) for s in drive]
    parts = {"Rod": bodies[group["rod"]], "Nut": bodies[group["nut"]]}
    shell = {f"Fixed{i}": s for i, s in enumerate(bodies) if i not in (group["rod"], group["nut"])}
    center = sum(trial["support_mm"])/2
    tip = center-_bounds(parts["Rod"])[1][0]
    face = center-_bounds(parts["Nut"])[1][0]
    start, stop = report["full_offsets_mm"]
    front, rear = _bounds(carriage)
    if (math.dist([tip, face, start, stop, center-rear[0], center-front[0]],
                  [axis.retracted_tip_mm, axis.mating_face_mm+stop, *plan["drive_offsets_mm"],
                   *(v+stop for v in axis.carriage_mm)]) > EPS):
        raise ValueError("retracted tip, nut, travel or carriage differs from the planned datums")
    low, high = axis.required_offsets_mm
    if low >= high or high >= stop:
        raise ValueError("require two distinct extended working poses")
    path = [(x, 0., 0.) for x in (0., stop-high, stop-low, stop-start)]
    # Different exclusion sets: the rod runs inside its own housing,
    # while the carriage has a dedicated rolling-interface check.
    checks = dict(
        rod_and_nut=check_translation(parts, dict(fixed, Rail=track), path, request.clearance_mm, 1024),
        carriage=check_translation({"Block": carriage}, fixed | shell, path, request.clearance_mm, 1024))
    gaps = {}
    for name, solid in parts.items():
        gap, volume = _distance(solid, carriage, [0., 0., 0.])
        gaps[name] = dict(gap_mm=gap, overlap_mm3=volume, meets_clearance=gap > request.clearance_mm)
    missing = dict(axis_y_mm=matrix[1][3], axis_above_block_mm=matrix[2][3]-rear[2],
                   tip_to_block_axial_mm=front[0]-_bounds(parts["Rod"])[1][0],
                   nut_to_block_axial_mm=front[0]-_bounds(parts["Nut"])[1][0])
    result = dict(basis=request.basis, status="hold", scope="prescribed_equal_translation_external_pairs",
                  group=group, working_offsets_mm=[low, high], free_offsets_mm=[start, stop],
                  clearance_mm=request.clearance_mm, checks=checks, constant_relative_gaps=gaps,
                  missing_joint=missing, connection_verified=False, internal_fit_verified=False,
                  nut_rod_model_overlap_mm3=_common(parts["Nut"], parts["Rod"]),
                  guide_status=report["travel"]["status"], retracted_readback=report["readback"],
                  motion_authorized=False, production_release=False, purchase_authorized=False, ends={})
    for key, offset in (("low", low), ("high", high)):
        ext = stop-offset
        vector = [0.]*3
        vector[group["axis"]] = ext*group["sign"]
        positioned = _mounted(carriage, translate(ext, 0., 0.)[:3])
        row = dict(offset_mm=offset, extension_mm=ext, local_translation_mm=vector,
                   tip_mm=tip-ext, nut_face_mm=face-ext, end_reserves_mm=[ext, axis.stroke_mm-ext],
                   guide_overlap_mm3=_common(positioned, track), readback=None)
        end = getattr(request, key)
        if end:
            _at_end(key, end, captures[key], report, drive, group, row)
        result["ends"][key] = row
    if bridge:
        from .traverse_bridge import trial_bridge

        local, records = bridge_data
        result["bridge"] = trial_bridge(bridge, result, carriage, parts, dict(fixed | shell, Rail=track),
                                        path, mounted["register"]["yz_mm"], local, records,
                                        report["travel"].get("continuous_penetration", False), probe_data)
        if bridge.rod_engagement and bridge.rod_engagement.setting:
            from .rod_setting import trial_setting

            result["bridge"]["rod_engagement"]["setting"] = trial_setting(
                bridge, result, axis, drive, parts, carriage, local, dict(fixed, Rail=track),
                mounted["register"]["yz_mm"], report["travel"].get("continuous_penetration", False),
                *setting_data, shell=shell)
        if bridge.fastening:
            from .bridge_fastening import trial_caps

            result["bridge"]["fastening"] = trial_caps(
                bridge, result, carriage, parts, dict(fixed | shell, Rail=track), path, local,
                *fastening_data, report["travel"].get("continuous_penetration", False))
    return result
